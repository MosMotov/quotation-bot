from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.enums import EnquiryStatus
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, ComparisonCandidate, QuotationLine
from app.services.decisions import EnquiryDecisionService
from app.services.quotations import QuotationService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_semantic_constraints_flow_through_postgres_decision_and_quotation(postgres_session_factory):
    factory = postgres_session_factory
    comparison_id = _selected_comparison(factory)
    with factory.begin() as session:
        sku = session.scalar(select(ComparisonCandidate.sku_normalized).where(
            ComparisonCandidate.comparison_id == comparison_id,
            ComparisonCandidate.is_selected.is_(True)))
        product = session.scalar(select(CatalogueProduct).where(CatalogueProduct.sku_normalized == sku))
        product.category = "Mouse"
        product.attributes_json = {"connectivity": "BT 5.0 + 2.4 GHz via USB receiver; USB receiver included",
                                   "dpi": 1600}
    parser = BatchParser([
        RequirementSet(request_type="SPECIFICATION", quantity=1, category="Mouse",
                       extra_constraints={"connection": "Bluetooth", "dpi_min": 1000}),
        RequirementSet(request_type="SPECIFICATION", quantity=1, category="Mouse",
                       extra_constraints={"connectivity": "2.4GHz USB receiver included"}),
        RequirementSet(request_type="SPECIFICATION", quantity=1, category="Mouse",
                       extra_constraints={"connection": "Bluetooth only"}),
        RequirementSet(request_type="SPECIFICATION", quantity=1, category="Mouse",
                       extra_constraints={"dpi_min": 2000}),
    ])
    results = EnquiryDecisionService(factory, FixedTrialClock(), parser=parser).process_enquiries(
        {"request_id": "SEMANTIC-SPEC", "body": "four specification-only mouse requests"})
    assert [result.status for result in results] == [EnquiryStatus.OFFER_SELECTED,
        EnquiryStatus.OFFER_SELECTED, EnquiryStatus.NO_VALID_OFFER, EnquiryStatus.NO_VALID_OFFER]
    quote = QuotationService(factory, FixedTrialClock()).confirm_offer(results[0].comparison_id)
    with factory() as session:
        lines = session.scalars(select(QuotationLine).where(
            QuotationLine.quotation_version_id == quote.version_id)).all()
        assert len(lines) == 1
        assert lines[0].sku == sku
