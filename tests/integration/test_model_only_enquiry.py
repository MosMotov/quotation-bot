from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, TelegramTextRequest
from tests.integration.test_telegram_text_requests import plan, setup
from tests.integration.test_telegram_supplier_uploads import message


@pytest.mark.parametrize('model,quantity', [('M185', 2), ('UNLISTED-MODEL-972', 2), ('M185', None)])
def test_model_only_request_searches_before_asking_product_type(postgres_session_factory, tmp_path, model, quantity):
    factory = postgres_session_factory
    gateway, workflow, worker, calls = setup(factory, tmp_path, [])
    with factory.begin() as session:
        product = session.scalar(select(CatalogueProduct).where(CatalogueProduct.lifecycle == 'Active'))
        product.model, product.brand, product.category = 'M185', 'Logitech', 'Mouse'
    observed = []
    def interpret(source):
        observed.append(source)
        return plan(RequirementSet(request_type='SPECIFICATION', quantity=quantity,
            brand='Logitech', extra_constraints={'model': model}))
    workflow.text_requests.interpreter = SimpleNamespace(interpret=interpret)
    workflow.handle_update(message(100, text=f'logitech {model}' + (' 2 units' if quantity else '')))
    assert worker.run_once()
    with factory() as session:
        request = session.scalar(select(TelegramTextRequest))
        assert request.status == ('COMPLETED' if quantity else 'WAITING_INPUT')
        assert bool(request.enquiry_id) == bool(quantity)
        if quantity is None:
            assert all('ประเภทสินค้า' not in question for question in request.plan_json['clarification_questions'])
    if model == 'M185':
        reference = observed[0]['catalogue_context']['product_references'][0]
        assert reference['model'] == 'M185'
        assert reference['category'] == 'Mouse' and reference['brand'] == 'Logitech'
