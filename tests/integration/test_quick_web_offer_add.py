from datetime import timedelta
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from app.clock import FixedTrialClock
from app.main import create_app
from app.persistence.models import WebSupplierOffer, QuotationLine
from app.services.web_offers import WebOfferService, selected_web_ids
from app.telegram.fake import FakeTelegramGateway
from tests.integration.test_web_quotations import mixed, offer
from tests.integration.test_telegram_workflow import _service, _callback


@pytest.mark.parametrize('stock', ['unknown', 'out_of_stock'])
def test_one_click_add_assumes_operator_confirmation_and_can_quote(postgres_session_factory, tmp_path, stock):
    factory, clock = postgres_session_factory, FixedTrialClock()
    result = mixed(factory)[2]
    data = {**offer(), 'stock_status': stock, 'stock_text': 'No current availability',
        'unverified': ['quantity'], 'checked_at': (clock.now()-timedelta(days=1)).isoformat()}
    source = WebOfferService(factory, clock).record(result.enquiry_item_id, data)
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.send_web_offer_choices(result.enquiry_id)
    workflow.handle_update(_callback(901, f'w:{source.id}:a'))
    workflow.handle_update(_callback(901, f'w:{source.id}:a'))
    with factory() as session:
        ids = selected_web_ids(session, result.enquiry_id)
        assert len(ids) == 1
        added = session.get(WebSupplierOffer, ids[0])
        assert added.confirmed_by == 'telegram:101' and added.confirmed_quantity == 2
        assert session.get(WebSupplierOffer, source.id).evidence_json == data
        assert session.scalar(select(func.count()).select_from(WebSupplierOffer)) == 2
    workflow.handle_update(_callback(902, f'n:{result.enquiry_id}:u'))
    assert len(gateway.documents) == 1
    with factory() as session:
        assert session.scalar(select(QuotationLine).where(QuotationLine.web_offer_id == ids[0])).quantity == 2


def test_missing_price_needs_only_price_to_add(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    result = mixed(factory)[2]
    source = WebOfferService(factory, clock).record(result.enquiry_item_id,
        {**offer(), 'unit_cost_thb': None, 'stock_status': 'unknown'})
    gateway = FakeTelegramGateway()
    workflow = _service(factory, gateway, tmp_path)
    workflow.send_web_offer_choices(result.enquiry_id)
    workflow.handle_update(_callback(903, f'w:{source.id}:a'))
    assert gateway.messages[-1][2][0][0][1].endswith(f'/web-offers/{source.id}/add')
    client = TestClient(create_app(factory, clock))
    page = client.get(f'/web-offers/{source.id}/add').text
    assert 'name="unit_cost_thb"' in page and 'name="note"' not in page and 'name="actor"' not in page
    response = client.post(f'/web-offers/{source.id}/add', data={'unit_cost_thb': '400.00',
        'evidence_hash': source.evidence_hash, 'quantity': 2}, follow_redirects=False)
    assert response.status_code == 303
    with factory() as session:
        assert len(selected_web_ids(session, result.enquiry_id)) == 1
