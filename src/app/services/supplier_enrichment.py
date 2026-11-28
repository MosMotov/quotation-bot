"""Supplement the searchable catalogue with source-validated supplier descriptions."""
from sqlalchemy import or_, select, text

from app.importers.vst_source import stable_hash, source_anomalies
from app.domain.schemas import CatalogueProductInput
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion, SupplierImport,
    SupplierObservation, SupplierProduct, WorkflowEvent)
from app.services.product_identity import synchronize_identities

CATALOGUE_FIELDS = ('brand', 'category', 'model', 'manufacturer_part_number', 'cpu_family',
    'installed_ram_gb', 'max_ram_gb', 'ssd_gb', 'os_edition', 'included_warranty_years', 'screen_size_inches')


def catalogued_observation():
    primary = select(CatalogueProduct.id).join(CatalogueVersion,
        CatalogueVersion.id == CatalogueProduct.catalogue_version_id).where(
        CatalogueVersion.is_current.is_(True),
        CatalogueProduct.sku_normalized == SupplierObservation.sku_normalized).exists()
    mapped = select(SupplierProduct.id).join(CatalogueKnowledgeLink,
        CatalogueKnowledgeLink.product_id == SupplierProduct.product_id).join(CatalogueProduct,
        CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id).join(CatalogueVersion,
        CatalogueVersion.id == CatalogueProduct.catalogue_version_id).where(
        CatalogueVersion.is_current.is_(True), SupplierProduct.mapping_status == 'MATCHED',
        SupplierProduct.supplier_id == SupplierObservation.supplier_id,
        SupplierProduct.sku_normalized == SupplierObservation.sku_normalized).exists()
    return or_(primary, mapped)


def enqueue_supplier_enrichment(session, queue, import_id, after_id=0):
    if session.scalar(select(SupplierObservation.id).where(
            SupplierObservation.supplier_import_id == import_id, SupplierObservation.id > after_id,
            SupplierObservation.is_valid.is_(True), SupplierObservation.description_raw.is_not(None),
            ~catalogued_observation()).limit(1)) is None:
        return None
    return queue.enqueue_in_session(session, 'ENRICH_SUPPLIER_CATALOGUE',
        {'supplier_import_id': import_id, 'after_id': after_id},
        entity_type='SUPPLIER_IMPORT', entity_id=import_id,
        dedupe_key=f'supplier-catalogue:{import_id}:{after_id}')


class SupplierCatalogueEnrichment:
    def __init__(self, factory, clock, analyser, queue=None):
        self.factory, self.clock, self.analyser, self.queue = factory, clock, analyser, queue

    def __call__(self, payload):
        return self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload, check_active):
        from app.services.jobs import InfrastructureJobError
        try:
            return self.run(payload, check_active)
        except (ValueError, OSError) as exc:
            raise InfrastructureJobError('Supplier catalogue extraction could not complete') from exc

    def run(self, payload, check_active=lambda: None):
        import_id, after_id = int(payload['supplier_import_id']), int(payload.get('after_id', 0))
        with self.factory() as session:
            snapshot = session.get(SupplierImport, import_id)
            version = session.scalar(select(CatalogueVersion).where(CatalogueVersion.is_current.is_(True)))
            if snapshot is None or not snapshot.is_current or version is None:
                return {'added': 0, 'remaining': False}
            rows = session.scalars(select(SupplierObservation).where(
                SupplierObservation.supplier_import_id == import_id, SupplierObservation.id > after_id,
                SupplierObservation.is_valid.is_(True), SupplierObservation.description_raw.is_not(None),
                *([SupplierObservation.id.in_(payload['observation_ids'])] if payload.get('observation_ids') else []),
                ~catalogued_observation()).order_by(SupplierObservation.id).limit(25)).all()
            sources = []
            for row in rows:
                values = {'source_id': str(row.id), 'brand_name': str(row.raw_values_json.get('Brand Name', '')),
                    'product_code': row.sku_normalized, 'product_name': row.description_raw,
                    'raw_values': row.raw_values_json, 'source_sheet': row.source_sheet, 'source_row': row.source_row}
                sources.append({**values, 'row_hash': stable_hash(values)})
        if not sources:
            return {'added': 0, 'remaining': False}
        check_active()
        analysed = self.analyser.analyse(sources)
        check_active()
        now, added = self.clock.now(), []
        with self.factory.begin() as session:
            session.execute(text('SELECT pg_advisory_xact_lock(853107192)'))
            snapshot = session.get(SupplierImport, import_id)
            version = session.scalar(select(CatalogueVersion).where(
                CatalogueVersion.is_current.is_(True)).with_for_update())
            if not snapshot.is_current or version is None:
                return {'added': 0, 'remaining': False}
            for row in analysed:
                observation = session.get(SupplierObservation, int(row['source_id']))
                if observation.supplier_import_id != import_id or observation.observation_hash != next(
                        original.observation_hash for original in rows if original.id == observation.id):
                    raise ValueError('Supplier evidence changed during catalogue enrichment')
                mapping = session.scalar(select(SupplierProduct).where(
                    SupplierProduct.supplier_id == snapshot.supplier_id,
                    SupplierProduct.sku_normalized == observation.sku_normalized))
                if mapping is not None and mapping.mapping_basis == 'manual':
                    continue
                if session.scalar(select(CatalogueProduct.id).where(
                        CatalogueProduct.catalogue_version_id == version.id,
                        CatalogueProduct.sku_normalized == observation.sku_normalized)):
                    continue
                attributes = dict(row['attributes'])
                if not attributes.get('brand') or not attributes.get('category'):
                    continue
                alternatives = {key: attributes.pop(key) for key in CATALOGUE_FIELDS
                    if isinstance(attributes.get(key), (list, dict))}
                if alternatives:
                    attributes['source_attribute_alternatives'] = alternatives
                core = {key: attributes.get(key) for key in ('brand', 'model', 'manufacturer_part_number',
                    'cpu_family', 'installed_ram_gb', 'max_ram_gb', 'ssd_gb', 'os_edition',
                    'included_warranty_years', 'screen_size_inches')}
                typed = CatalogueProductInput(sku_raw=observation.sku_raw,
                    sku_normalized=observation.sku_normalized, category=attributes['category'],
                    product_name=observation.description_raw, lifecycle='Active', notes=None,
                    source_sheet=observation.source_sheet, source_row=observation.source_row,
                    raw_values=observation.raw_values_json, **core)
                if (typed.installed_ram_gb is not None and typed.max_ram_gb is not None
                        and typed.max_ram_gb < typed.installed_ram_gb):
                    raise ValueError('Source memory capacity requires review')
                core = {key: getattr(typed, key) for key in core}
                product = CatalogueProduct(catalogue_version_id=version.id,
                    sku_raw=observation.sku_raw, sku_normalized=observation.sku_normalized,
                    product_name=observation.description_raw, category=attributes['category'],
                    unit_of_measure='unit', lifecycle='Active', **core,
                    attributes_json=attributes,
                    attribute_units_json={key: definition['unit'] for key, definition in row['attribute_definitions'].items()},
                    attribute_evidence_json=row['attribute_evidence'],
                    extraction_status='NEEDS_REVIEW' if source_anomalies(attributes, observation.description_raw) else 'COMPLETE',
                    extraction_version='supplier-source-1', source_sheet=observation.source_sheet,
                    source_row=observation.source_row, raw_values_json={**observation.raw_values_json,
                        '_supplier_observation_id': observation.id}, created_at=now)
                session.add(product)
                session.flush()
                added.append(product.id)
            synchronized = synchronize_identities(session, now) if added else {}
            session.add(WorkflowEvent(entity_type='SUPPLIER_IMPORT', entity_id=import_id,
                event_type='SUPPLIER_CATALOGUE_ENRICHED', payload_json={'catalogue_version_id': version.id,
                    'product_ids': added, 'source_observation_ids': [int(row['source_id']) for row in analysed],
                    'synchronized': synchronized}, actor_type='SYSTEM', created_at=now))
            if self.queue:
                from app.services.research_queue import enqueue_evidence_reevaluations
                for mapping in session.scalars(select(SupplierProduct).where(
                        SupplierProduct.latest_observation_id.in_([int(row['source_id']) for row in analysed]),
                        SupplierProduct.mapping_status == 'MATCHED')):
                    enqueue_evidence_reevaluations(session, self.queue, mapping.product_id,
                        revision=f'supplier-catalogue:{import_id}:{sources[-1]["source_id"]}',
                        supplier_product_id=mapping.id)
                enqueue_supplier_enrichment(session, self.queue, import_id, int(sources[-1]['source_id']))
        return {'added': len(added), 'product_ids': added, 'remaining': True,
            'after_id': int(sources[-1]['source_id'])}
