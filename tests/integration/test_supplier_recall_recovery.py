from sqlalchemy import select, func

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import (CatalogueProduct, Comparison, ComparisonCandidate, EnquiryRequirement,
    Job, SupplierProduct, CatalogueKnowledgeLink)
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.product_knowledge import ProductKnowledgeService
from app.services.sourcing_knowledge import supplier_knowledge_pages
from app.services.supplier_recovery import schedule_supplier_recovery
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_relevant_old_section_beats_new_documents_and_first_page(postgres_session_factory, tmp_path):
    factory = postgres_session_factory
    knowledge = ProductKnowledgeService(factory, FixedTrialClock(), tmp_path)
    text = 'HP TestModel recommended monthly print volume 750 to 4000 pages/month'
    wanted = knowledge.store_document('https://maker.example/old', text.encode(), 'text/html',
        [{'text': 'legal information ' * 2500}, {'text': text}])
    for i in range(10):
        other = f'Printer warranty terms {i}'
        knowledge.store_document(f'https://maker.example/new{i}', other.encode(), 'text/html', [{'text': other}])
    req = RequirementSet(request_type='SPECIFICATION', category='Printer', quantity=2,
        extra_constraints={'monthly_print_volume': '3000 pages/month/device'})
    pages = supplier_knowledge_pages(factory, req, 999)
    assert pages[0]['document_version_id'] == wanted
    assert text in pages[0]['text'] and len(pages) == 8 and pages[0]['retrieval_has_more']


def test_model_recovery_reenters_original_selection_and_is_idempotent(postgres_session_factory, monkeypatch):
    factory, clock = postgres_session_factory, FixedTrialClock()
    comparison = _selected_comparison(factory)
    with factory() as session:
        selected = session.scalar(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == comparison,
            ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, selected.catalogue_product_id)
        identity = session.scalar(select(CatalogueKnowledgeLink.product_id).where(CatalogueKnowledgeLink.catalogue_product_id == product.id))
        supplier = session.scalar(select(SupplierProduct).where(SupplierProduct.product_id == identity))
    req = RequirementSet(request_type='SPECIFICATION', quantity=1, category=product.category, brand=product.brand)
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([req]), research_queue=DurableJobQueue(factory, clock))
    result = service.process_enquiries({'request_id':'RECOVERY', 'body':'same original requirements'})[0]
    search = {'supplier_model_matches':[{'supplier_product_id':supplier.id, 'model':product.model or product.sku_normalized}], 'model_candidates':[
        {'source_url':'https://maker.example/spec', 'model':product.model or product.sku_normalized}]}
    queue = DurableJobQueue(factory, clock)
    with factory.begin() as session:
        audit = schedule_supplier_recovery(session, queue, result.enquiry_item_id, search)
        count = session.scalar(select(func.count()).select_from(Job))
        again = schedule_supplier_recovery(session, queue, result.enquiry_item_id, search)
        assert again == audit and session.scalar(select(func.count()).select_from(Job)) == count
        assert product.id in audit['catalogue_product_ids'] and audit['reevaluation_job_id']
        assert session.scalar(select(Job.id).where(Job.job_type == 'ANALYSE_PRODUCT_DOCUMENT',
            Job.payload_json['url'].astext == 'https://maker.example/spec')) is not None
    monkeypatch.setattr(EnquiryDecisionService, '_query_catalogue', staticmethod(lambda *args: []))
    monkeypatch.setattr('app.services.supplier_second_pass.second_pass',
        lambda session, version, req, products, result, evaluate, **kw: (products, result, {'status':'TEST_DISABLED'}))
    recovered = service.reevaluate(result.enquiry_id, revision=audit['revision'])[0]
    assert recovered.status == 'OFFER_SELECTED'
    with factory() as session:
        stored = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == result.enquiry_item_id))
        assert stored.raw_extraction_json['requirements']['quantity'] == 1
        assert stored.raw_extraction_json['requirements']['brand'] == req.brand
        assert 'discovered_supplier_models' in stored.raw_extraction_json['supplier_retrieval']['channels']
    from app.services.quotations import QuotationService
    QuotationService(factory, clock).confirm_offer(recovered.comparison_id)
    with factory.begin() as session:
        closed = schedule_supplier_recovery(session, queue, result.enquiry_item_id, search)
        assert closed == {'status':'CLOSED_ENQUIRY'}


def test_unresolved_supplier_identity_is_not_automatically_approved(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        comparison = session.get(Comparison, comparison_id)
        supplier = session.scalar(select(SupplierProduct).limit(1))
        supplier.product_id = None
        supplier.mapping_status = 'PENDING'
        session.flush()
        audit = schedule_supplier_recovery(session, DurableJobQueue(factory, clock), comparison.enquiry_item_id,
            {'supplier_model_matches':[{'supplier_product_id':supplier.id}]})
        assert audit['status'] == 'IDENTITY_REVIEW_REQUIRED'
        assert not audit['catalogue_product_ids'] and not audit['research_job_ids']
        assert 'reevaluation_job_id' not in audit
