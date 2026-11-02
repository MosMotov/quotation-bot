import pytest
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, ComparisonCandidate
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.quotations import QuotationService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


@pytest.mark.parametrize('value,unit,expected', [
    (7, 'GB/s', 'pass'), (7000, 'Mbps', 'unknown'),
    ('not published', 'MB/s', 'unknown'), (4.8, 'GB/s', 'fail'),
])
def test_specialized_units_flow_through_research_and_quotation(postgres_session_factory, value, unit, expected):
    factory, clock = postgres_session_factory, FixedTrialClock()
    initial = _selected_comparison(factory)
    with factory.begin() as session:
        selected = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, selected.catalogue_product_id)
        product.category = 'SSD'
        product.attributes_json = {'read_speed_mb_s': value}
        product.attribute_units_json = {'read_speed_mb_s': unit}
        product_id = product.id
    request = RequirementSet(request_type='SPECIFICATION', category='SSD', quantity=2,
        extra_constraints={'read_speed_mb_s_min': 6000})
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([request]),
        research_queue=DurableJobQueue(factory, clock))
    result = service.process_enquiry({'request_id': 'SPEED-UNIT', 'body': 'SSD read speed at least 6000 MB/s, 2 units'})
    with factory() as session:
        rows = session.scalars(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == result.comparison_id,
            ComparisonCandidate.catalogue_product_id == product_id)).all()
        assert rows
        for row in rows:
            details = row.validation_details_json
            assert details['requirement_checks'][0]['status'] == expected
            if expected == 'unknown':
                assert details['knowledge_research']['job_id']
                assert details['knowledge_research']['missing'] == ['read_speed_mb_s']
            elif expected == 'fail':
                assert not details.get('knowledge_research', {}).get('job_id')
            if expected != 'pass':
                assert not row.is_eligible
    if expected == 'pass':
        assert result.status == 'OFFER_SELECTED'
        quotes = QuotationService(factory, clock)
        draft = quotes.confirm_offer(result.comparison_id)
        revised = quotes.revise(draft.version_id, quantity=3)
        assert quotes.approve(revised.version_id, revised.content_hash, 'unit-reviewer') is not None
    else:
        assert result.status == 'NO_VALID_OFFER'
