from sqlalchemy import select
import pytest

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, ComparisonCandidate
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.quotations import QuotationService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_numeric_choice_preserves_supplier_and_quote_requirements(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    initial = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        product.category, product.installed_ram_gb, product.attributes_json = 'Notebook', 16, {}
    service = EnquiryDecisionService(factory, clock,
        parser=BatchParser([RequirementSet(request_type='SPECIFICATION', category='Notebook', quantity=2,
            extra_constraints={'installed_ram_gb': '16 or 32'})]), research_queue=DurableJobQueue(factory, clock))
    result = service.process_enquiry({'request_id': 'NUMERIC-CHOICE', 'body': 'RAM 16 or 32 GB, two units'})
    assert result.status == 'OFFER_SELECTED'
    with factory() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == result.comparison_id, ComparisonCandidate.is_selected.is_(True)))
        assert candidate.validation_details_json['requirement_checks'][0]['status'] == 'pass'
        assert candidate.validation_details_json['requirement_checks'][0]['actual'] is not None
    quotes = QuotationService(factory, clock)
    draft = quotes.confirm_offer(result.comparison_id)
    revised = quotes.revise(draft.version_id, quantity=3)
    assert quotes.approve(revised.version_id, revised.content_hash, 'test-reviewer') is not None


@pytest.mark.parametrize('constraint', ['Exactly 16 GB OR exactly 32 GB per device only; 24 GB is not accepted.', '16 cats'])
def test_unreadable_numeric_constraint_keeps_supplier_in_research(postgres_session_factory, constraint):
    factory, clock = postgres_session_factory, FixedTrialClock()
    initial = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        product.category, product.installed_ram_gb, product.attributes_json = 'Notebook', 16, {}
        product_id = product.id
    service = EnquiryDecisionService(factory, clock,
        parser=BatchParser([RequirementSet(request_type='SPECIFICATION', category='Notebook', quantity=2,
            extra_constraints={'installed_ram_gb': constraint})]), research_queue=DurableJobQueue(factory, clock))
    result = service.process_enquiry({'request_id': 'NUMERIC-UNKNOWN', 'body': constraint})
    assert result.status == 'NO_VALID_OFFER'
    with factory() as session:
        candidates = session.scalars(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == result.comparison_id,
            ComparisonCandidate.catalogue_product_id == product_id)).all()
        assert candidates
        for candidate in candidates:
            details = candidate.validation_details_json
            assert details['requirement_checks'][0]['status'] == 'unknown'
            assert details['knowledge_research']['job_id']
            assert not candidate.is_eligible
