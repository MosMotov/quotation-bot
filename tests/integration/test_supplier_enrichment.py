from unittest.mock import Mock

from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.importers.registry import default_registry
from app.importers.catalogue import CatalogueImporter
from app.persistence.models import CatalogueProduct, SupplierObservation, SupplierProduct
from app.services.decisions import EnquiryDecisionService
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.supplier_enrichment import SupplierCatalogueEnrichment
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison


def test_existing_manufacturer_alias_does_not_create_a_second_catalogue_target(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue_workbook(
        tmp_path / 'catalogue.xlsx', sku='CATALOGUE-CODE',
        extra_columns={'Manufacturer part number': 'SUPPLIER-CODE'}))
    imported = SupplierImportService(factory, clock, default_registry()).import_file(
        'SUPPLIER_A', supplier_a_workbook(tmp_path / 'supplier.xlsx', sku='SUPPLIER-CODE'))
    with factory() as session:
        mapping = session.scalar(select(SupplierProduct).where(SupplierProduct.sku_normalized == 'SUPPLIER-CODE'))
        assert mapping.mapping_status == 'MATCHED'
    analyser = Mock()
    assert SupplierCatalogueEnrichment(factory, clock, analyser).run(
        {'supplier_import_id': imported.import_id})['added'] == 0
    analyser.analyse.assert_not_called()


def test_new_supplier_model_becomes_searchable_with_source_evidence(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    _selected_comparison(factory)
    result = SupplierImportService(factory, clock, default_registry()).import_file(
        'SUPPLIER_A', supplier_a_workbook(tmp_path / 'new.xlsx', sku='21SX003YTH', stock=5))
    with factory.begin() as session:
        observation = session.scalar(select(SupplierObservation).where(
            SupplierObservation.supplier_import_id == result.import_id))
        observation.description_raw = 'Lenovo ThinkPad E14 G7 Notebook 16GB RAM 3YR Onsite,1 Year On-site'
    analyser = Mock()
    def analyse(rows):
        attributes = {'brand': 'Lenovo', 'category': 'Notebook', 'model': 'ThinkPad E14 G7',
                      'installed_ram_gb': 16, 'included_warranty_years': [3, 1]}
        return [{**row, 'attributes': attributes,
            'attribute_evidence': {key: row['product_name'] for key in attributes},
            'attribute_definitions': {key: {'unit': 'GB' if key == 'installed_ram_gb' else None}
                                     for key in attributes}} for row in rows]
    analyser.analyse.side_effect = analyse
    service = SupplierCatalogueEnrichment(factory, clock, analyser)
    payload = {'supplier_import_id': result.import_id}
    assert service.run(payload)['added'] == 1
    assert service.run(payload)['added'] == 0
    analyser.analyse.assert_called_once()
    with factory() as session:
        product = session.scalar(select(CatalogueProduct).where(CatalogueProduct.sku_normalized == '21SX003YTH'))
        assert product.attribute_evidence_json['model'] == observation.description_raw
        assert product.included_warranty_years is None
        assert product.attributes_json['source_attribute_alternatives']['included_warranty_years'] == [3, 1]
        mapping = session.scalar(select(SupplierProduct).where(SupplierProduct.sku_normalized == '21SX003YTH'))
        assert mapping.mapping_status == 'MATCHED'
    request = RequirementSet(request_type='SPECIFICATION', quantity=1, category='Notebook', brand='Lenovo',
        extra_constraints={'model': 'ThinkPad E14 G7', 'quotation_group': 'ใบที่ 3'})
    decisions = EnquiryDecisionService(factory, clock, parser=BatchParser([request]))
    selected = decisions.process_enquiry({'request_id': 'new-source-model', 'body': 'ThinkPad E14 G7'})
    assert selected.status == 'OFFER_SELECTED'
    request.installed_ram_gb_min = 32
    decisions.parser = BatchParser([request])
    assert decisions.process_enquiry({'request_id': 'insufficient-ram', 'body': '32GB RAM'}).status == 'NO_VALID_OFFER'
    request.installed_ram_gb_min, request.included_warranty_years_min = None, 3
    decisions.parser = BatchParser([request])
    assert decisions.process_enquiry({'request_id': 'ambiguous-warranty', 'body': '3 years warranty'}).status == 'NO_VALID_OFFER'
    SupplierImportService(factory, clock, default_registry()).import_file(
        'SUPPLIER_A', supplier_a_workbook(tmp_path / 'changed.xlsx', sku='21SX003YTH', stock=6))
    with factory() as session:
        mapping = session.scalar(select(SupplierProduct).where(SupplierProduct.sku_normalized == '21SX003YTH'))
        assert mapping.mapping_status != 'MATCHED'
