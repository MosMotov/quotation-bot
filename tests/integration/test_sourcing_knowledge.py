from sqlalchemy import select

from app.clock import FixedTrialClock
from app.persistence.models import CatalogueProduct, ComparisonCandidate, SupplierProduct, SupplierObservation
from app.services.sourcing_knowledge import supplier_model_matches, supplier_knowledge_pages
from app.domain.schemas import RequirementSet
from tests.integration.test_quotations import _selected_comparison


def test_supplier_recheck_retains_unmapped_rows_and_rejects_model_suffix(postgres_session_factory):
    factory = postgres_session_factory
    comparison = _selected_comparison(factory)
    with factory.begin() as session:
        rows = session.scalars(select(SupplierProduct).order_by(SupplierProduct.id).limit(2)).all()
        assert len(rows) == 2
        rows[0].description = 'Logitech M185 wireless mouse'
        rows[0].mapping_status = 'PENDING'
        rows[0].product_id = None
        rows[1].description = 'Logitech M185D wireless mouse'
        wanted = rows[0].id
    matches = supplier_model_matches(factory, [{'brand': 'Logitech', 'model': 'M185'}])
    assert [row['supplier_product_id'] for row in matches] == [wanted]
    assert matches[0]['status'] == 'REQUIRES_EVALUATION'
    assert matches[0]['mapping_status'] == 'PENDING'
    req = RequirementSet(request_type='SPECIFICATION', category='Mouse', quantity=2)
    assert supplier_knowledge_pages(factory, req, comparison) == []


def test_report_supplies_knowledge_and_rechecks_models(postgres_session_factory, monkeypatch):
    from app.services.enquiry_report import EnquiryReportService
    from app.services.google_supplier_search import GoogleSupplierSearch
    from tests.integration.test_web_quotations import mixed
    from tests.unit.test_google_supplier_search import config
    factory = postgres_session_factory
    result = mixed(factory)[2]
    calls = []
    def search(self, requirements, *, knowledge_pages, supplier_lookup):
        calls.append(supplier_lookup([{'brand': 'Logitech', 'model': 'M185'}]))
        return {'status':'NOT_FOUND', 'offers':[], 'warnings':[], 'supplier_model_matches':[
            {'model':'M185', 'sku':'TEST-M185'}]}
    monkeypatch.setattr(GoogleSupplierSearch, 'search', search)
    parts, _ = EnquiryReportService(factory, FixedTrialClock(), GoogleSupplierSearch(config=config())).build([result])
    assert calls and 'TEST-M185' in '\n'.join(parts)
