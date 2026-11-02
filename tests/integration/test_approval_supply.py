from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.persistence.models import (Approval, CatalogueProduct, QuotationLine,
    QuotationLineSupplierAllocation, QuotationVersion, SupplierImport, SupplierObservation)
from app.services.quotations import QuotationService
from app.services.decisions import EnquiryDecisionService
from app.domain.schemas import RequirementSet
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


@pytest.mark.parametrize("change", ["stock", "price", "snapshot", "lifecycle"])
def test_first_approval_revalidates_frozen_supply_without_mutating_quote(postgres_session_factory, change):
    factory = postgres_session_factory
    service = QuotationService(factory, FixedTrialClock())
    draft = service.confirm_offer(_selected_comparison(factory))
    with factory.begin() as session:
        line = session.scalar(select(QuotationLine).where(QuotationLine.quotation_version_id == draft.version_id))
        allocation = session.scalar(select(QuotationLineSupplierAllocation).where(
            QuotationLineSupplierAllocation.quotation_line_id == line.id))
        observation = session.get(SupplierObservation, allocation.supplier_observation_id)
        if change == "stock":
            observation.stock_qty = 0
        elif change == "price":
            observation.unit_cost_thb += Decimal("1")
        elif change == "snapshot":
            session.get(SupplierImport, observation.supplier_import_id).is_current = False
        else:
            session.get(CatalogueProduct, line.catalogue_product_id).lifecycle = "Discontinued"
    with pytest.raises(ValueError, match="refresh the quotation"):
        service.approve(draft.version_id, draft.content_hash, "test")
    with factory() as session:
        version = session.get(QuotationVersion, draft.version_id)
        assert version.status == "PENDING_APPROVAL"
        assert version.content_hash == draft.content_hash
        assert session.scalar(select(func.count()).select_from(Approval)) == 0


def test_approval_checks_stock_shared_by_multiple_quote_lines(postgres_session_factory):
    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    with factory() as session:
        product = session.scalar(select(CatalogueProduct).order_by(CatalogueProduct.id))
        sku = product.sku_normalized
    parser = BatchParser([RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=amount)
        for amount in (1, 2)])
    results = EnquiryDecisionService(factory, clock, parser=parser).process_enquiries({
        "request_id": "SHARED-APPROVAL-STOCK", "body": "same product on two lines"})
    service = QuotationService(factory, clock)
    draft = service.confirm_offers([row.comparison_id for row in results])
    with factory.begin() as session:
        allocations = session.scalars(select(QuotationLineSupplierAllocation).join(QuotationLine,
            QuotationLine.id == QuotationLineSupplierAllocation.quotation_line_id).where(
            QuotationLine.quotation_version_id == draft.version_id)).all()
        assert len(allocations) == 2
        assert len({row.supplier_observation_id for row in allocations}) == 1
        session.get(SupplierObservation, allocations[0].supplier_observation_id).stock_qty = 2
    with pytest.raises(ValueError, match="Combined quantity"):
        service.approve(draft.version_id, draft.content_hash, "test")
