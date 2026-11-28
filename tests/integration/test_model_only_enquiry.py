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
            assert any('พบในแค็ตตาล็อก' in msg[1] and 'Logitech' in msg[1] for msg in gateway.messages)
    if model == 'M185':
        reference = observed[0]['catalogue_context']['product_references'][0]
        assert reference['model'] == 'M185'
        assert reference['category'] == 'Mouse' and reference['brand'] == 'Logitech'


def test_thai_adjacent_alternative_part_number(postgres_session_factory, tmp_path):
    from app.parsers.catalogue_context import prompt_catalogue_context
    from app.persistence.models import ProductIdentifier
    from app.services.decisions import EnquiryDecisionService

    setup(postgres_session_factory, tmp_path, [])
    with postgres_session_factory.begin() as session:
        product = session.scalar(select(CatalogueProduct).where(CatalogueProduct.lifecycle == 'Active')
                                 .order_by(CatalogueProduct.sku_normalized.desc()))
        code = 'EP2-06630/TH'
        session.add(ProductIdentifier(catalogue_product_id=product.id, identifier_raw=code,
            identifier_normalized=code, identifier_type='MPN'))
        session.flush()
        query = 'ขอราคาep2-06630/thจำนวน2กล่อง'
        context = EnquiryDecisionService._catalogue_context(session, product.catalogue_version_id, query_text=query)
        reference = prompt_catalogue_context(context, query)['product_references'][0]
        assert reference['sku_normalized'] == product.sku_normalized
        assert reference['matched_aliases'] == [code]
