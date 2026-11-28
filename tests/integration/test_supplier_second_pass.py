from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, ComparisonCandidate, EnquiryRequirement, WorkflowEvent
from app.services.decisions import EnquiryDecisionService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def target(factory):
    comparison = _selected_comparison(factory)
    with factory() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == comparison, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        return product.id, product.category, product.brand, product.sku_normalized


def test_second_pass_recovers_a_supplier_omitted_by_first_retrieval(postgres_session_factory, monkeypatch):
    factory = postgres_session_factory
    product_id, category, brand, _ = target(factory)
    monkeypatch.setattr(EnquiryDecisionService, '_query_catalogue', staticmethod(lambda *args: []))
    req = RequirementSet(request_type='SPECIFICATION', category=category, brand=brand, quantity=1)
    service = EnquiryDecisionService(factory, FixedTrialClock(), parser=BatchParser([req]))
    result = service.process_enquiries({'request_id': 'SECOND-PASS', 'body': 'supplier omitted from first retrieval'})[0]
    assert result.status == 'OFFER_SELECTED'
    with factory() as session:
        metrics = session.scalar(select(WorkflowEvent.payload_json).where(
            WorkflowEvent.entity_id == result.comparison_id, WorkflowEvent.entity_type == 'COMPARISON',
            WorkflowEvent.event_type == 'SUPPLIER_SEARCH_METRICS'))
        audit = metrics['second_pass']
        assert audit['status'] == 'COMPLETE' and audit['initial_products'] == 0
        assert product_id in audit['recovered_eligible_products']
        record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
        assert record.category == category and record.brand == brand and record.ssd_gb_min is None


def test_second_pass_keeps_impossible_specification_and_exact_identifier(postgres_session_factory, monkeypatch):
    factory = postgres_session_factory
    _, category, brand, sku = target(factory)
    monkeypatch.setattr(EnquiryDecisionService, '_query_catalogue', staticmethod(lambda *args: []))
    for name, req, expected in [
        ('IMPOSSIBLE', RequirementSet(request_type='SPECIFICATION', category=category,
            brand=brand, quantity=1, ssd_gb_min=999999), 'COMPLETE'),
        ('EXACT', RequirementSet(request_type='EXACT_SKU', exact_sku=sku, quantity=1), 'EXACT_IDENTIFIER_PRESERVED'),
    ]:
        result = EnquiryDecisionService(factory, FixedTrialClock(), parser=BatchParser([req])).process_enquiries(
            {'request_id': name, 'body': name})[0]
        assert result.status != 'OFFER_SELECTED'
        with factory() as session:
            metrics = session.scalar(select(WorkflowEvent.payload_json).where(
                WorkflowEvent.entity_id == result.comparison_id, WorkflowEvent.entity_type == 'COMPARISON',
                WorkflowEvent.event_type == 'SUPPLIER_SEARCH_METRICS'))
            assert metrics['second_pass']['status'] == expected
            assert not metrics['second_pass']['recovered_eligible_products']


def test_second_pass_limit_reports_unexamined_products(postgres_session_factory):
    from app.domain.matching import select_offer
    from app.services.supplier_catalogue import supplier_offers
    from app.services.supplier_second_pass import second_pass
    factory = postgres_session_factory
    product_id, category, brand, _ = target(factory)
    req = RequirementSet(request_type='SPECIFICATION', category=category, brand=brand, quantity=1)
    with factory() as session:
        version = session.get(CatalogueProduct, product_id).catalogue_version_id
        def evaluate(products):
            return select_offer(req, EnquiryDecisionService._catalogue_offers(session, products, use_knowledge=True),
                supplier_offers(session, products, use_knowledge=True), FixedTrialClock().now())
        empty = evaluate([])
        products, result, audit = second_pass(session, version, req, [], empty, evaluate, enabled=True, limit=1)
        assert len(products) == 1 and audit['status'] == 'PARTIAL' and audit['remaining_products'] > 0
        products, result, audit = second_pass(session, version, req, [], empty, evaluate, enabled=False)
        assert not products and result is empty and audit['status'] == 'DISABLED'
