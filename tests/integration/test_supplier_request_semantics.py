from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.enums import EnquiryStatus
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, ComparisonCandidate, EnquiryItem, EnquiryRequirement
from app.services.decisions import EnquiryDecisionService
from app.services.quotations import QuotationService
from app.services.web_offers import requirements_hash
from app.domain.web_offer_evidence import digest
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_alternatives_and_preferences_survive_enquiry_reevaluation_and_quote(postgres_session_factory):
    factory = postgres_session_factory
    comparison = _selected_comparison(factory)
    with factory.begin() as session:
        candidate = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == comparison, ComparisonCandidate.is_selected.is_(True)))
        product = session.get(CatalogueProduct, candidate.catalogue_product_id)
        product.category = "Printer"
        product.attributes_json = {}
        brand = product.brand
    request = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"brand": f"{brand} or OtherBrand", "brand_preference": "OtherBrand preferred"})
    clock = FixedTrialClock()
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([request]))
    found = service.process_enquiries({"request_id": "OPTIONAL-BRAND", "body": "two printers, optional brand"})[0]
    assert found.status == EnquiryStatus.OFFER_SELECTED
    with factory() as session:
        record = session.scalar(select(EnquiryRequirement).where(
            EnquiryRequirement.enquiry_item_id == found.enquiry_item_id))
        assert record.extra_constraints_json == {"brand": f"{brand} or OtherBrand"}
        assert record.raw_extraction_json["requirements"]["preferences"] == {"brand": "OtherBrand preferred"}
        item = session.get(EnquiryItem, found.enquiry_item_id)
        restored = QuotationService._requirements(session, item)
        assert restored.preferences == {"brand": "OtherBrand preferred"}
        assert requirements_hash(session, item) == digest(restored.model_dump(mode="json", exclude={"preferences"}))
    refreshed = service.reevaluate(found.enquiry_id, revision="preference-roundtrip")[0]
    assert refreshed.status == EnquiryStatus.OFFER_SELECTED
    quotes = QuotationService(factory, clock)
    draft = quotes.confirm_offer(refreshed.comparison_id)
    revised = quotes.revise(draft.version_id, quantity=3)
    approval = quotes.approve(revised.version_id, revised.content_hash, "test-operator")
    assert approval is not None
