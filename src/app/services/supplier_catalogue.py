"""Retrieve supplier observations using explicit product identity mappings."""
from sqlalchemy import or_, select, tuple_

from app.domain.enums import ConflictStatus, ImportStatus
from app.importers.normalization import normalize_sku
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion, SupplierImport,
    SupplierObservation, SupplierObservationConflict, SupplierProduct)


def supplier_offers(session, products, *, exact_sku=None, supplier_id=None, include_unmapped=False, use_knowledge=None):
    from app.services.decisions import EnquiryDecisionService
    from app.services.knowledge_rollout import mode_for

    if use_knowledge is None:
        use_knowledge = bool(products) and all(mode_for(row.category) == "active" for row in products)
    include_unmapped = include_unmapped and use_knowledge

    product_ids = {row.id for row in products}
    stable_ids = select(CatalogueKnowledgeLink.product_id).where(CatalogueKnowledgeLink.catalogue_product_id.in_(product_ids))
    mappings = session.scalars(select(SupplierProduct).where(
        SupplierProduct.product_id.in_(stable_ids), SupplierProduct.mapping_status == "MATCHED")).all() if use_knowledge else []
    pairs = {(row.supplier_id, row.sku_normalized) for row in mappings}
    skus = {row.sku_normalized for row in products}
    if exact_sku:
        skus.add(normalize_sku(exact_sku))
    if not skus and not pairs and not include_unmapped:
        return []
    filters = [SupplierObservation.sku_normalized.in_(skus),
        tuple_(SupplierObservation.supplier_id, SupplierObservation.sku_normalized).in_(pairs)]
    if include_unmapped:
        current_target = select(CatalogueKnowledgeLink.catalogue_product_id).join(CatalogueProduct,
            CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id).join(CatalogueVersion,
            CatalogueVersion.id == CatalogueProduct.catalogue_version_id).where(
            CatalogueKnowledgeLink.product_id == SupplierProduct.product_id, CatalogueVersion.is_current.is_(True)).exists()
        # Missing identity cannot prove category/brand mismatch; retain it for review.
        filters.append(~select(SupplierProduct.id).where(SupplierProduct.supplier_id == SupplierObservation.supplier_id,
            SupplierProduct.sku_normalized == SupplierObservation.sku_normalized,
            SupplierProduct.mapping_status == "MATCHED", current_target).exists())
    observations = session.scalars(select(SupplierObservation).join(SupplierImport,
        SupplierImport.id == SupplierObservation.supplier_import_id).where(
        SupplierImport.is_current.is_(True), SupplierImport.status == ImportStatus.COMPLETED,
        or_(*filters),
        *([SupplierObservation.supplier_id == supplier_id] if supplier_id is not None else []))
        .distinct(SupplierObservation.supplier_id, SupplierObservation.sku_normalized)
        .order_by(SupplierObservation.supplier_id, SupplierObservation.sku_normalized,
            SupplierObservation.source_timestamp.desc().nulls_last(), SupplierObservation.id.desc())).all()
    observed_pairs = {(row.supplier_id, row.sku_normalized) for row in observations}
    if not use_knowledge:
        conflicts = session.scalars(select(SupplierObservationConflict).join(SupplierImport,
            SupplierImport.id == SupplierObservationConflict.incoming_import_id).where(
            SupplierImport.is_current.is_(True), SupplierObservationConflict.status == ConflictStatus.OPEN,
            tuple_(SupplierObservationConflict.supplier_id, SupplierObservationConflict.sku_normalized).in_(observed_pairs))).all()
        conflict_keys = {(row.supplier_id, row.sku_normalized, row.source_timestamp) for row in conflicts}
        mappings = {(row.supplier_id, row.sku_normalized): row for row in session.scalars(select(SupplierProduct).where(
            tuple_(SupplierProduct.supplier_id, SupplierProduct.sku_normalized).in_(observed_pairs)))}
        identities = dict(session.execute(select(CatalogueProduct.sku_normalized, CatalogueKnowledgeLink.product_id)
            .join(CatalogueKnowledgeLink, CatalogueKnowledgeLink.catalogue_product_id == CatalogueProduct.id)
            .where(CatalogueProduct.id.in_(product_ids))).all())
        baseline = []
        for row in observations:
            offer = EnquiryDecisionService._supplier_offer(row, conflict_keys)
            mapping = mappings.get((row.supplier_id, row.sku_normalized))
            # Rollback must not reactivate a source identity already disproved by review.
            if mapping and (mapping.mapping_status == "CONFLICT" or
                    (mapping.mapping_basis == "manual" and mapping.product_id is None) or
                    (mapping.product_id is not None and mapping.product_id != identities.get(row.sku_normalized))):
                offer.identity_status, offer.supplier_product_id = "unmapped", mapping.id
            baseline.append(offer)
        return baseline
    current_mappings = {(row.supplier_id, row.sku_normalized): row for row in session.scalars(
        select(SupplierProduct).where(tuple_(SupplierProduct.supplier_id, SupplierProduct.sku_normalized).in_(observed_pairs)))}
    targets = {}
    for stable_id, catalogue_id in session.execute(select(CatalogueKnowledgeLink.product_id, CatalogueProduct.id)
        .join(CatalogueProduct, CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id).where(
        CatalogueProduct.catalogue_version_id.in_({row.catalogue_version_id for row in products}),
        CatalogueKnowledgeLink.product_id.in_({row.product_id for row in current_mappings.values() if row.product_id is not None}))):
        targets.setdefault(stable_id, set()).add(catalogue_id)
    conflicts = session.scalars(select(SupplierObservationConflict).join(SupplierImport,
        SupplierImport.id == SupplierObservationConflict.incoming_import_id).where(
        SupplierImport.is_current.is_(True), SupplierObservationConflict.status == ConflictStatus.OPEN,
        tuple_(SupplierObservationConflict.supplier_id, SupplierObservationConflict.sku_normalized).in_(observed_pairs))).all()
    conflict_keys = {(row.supplier_id, row.sku_normalized, row.source_timestamp) for row in conflicts}
    result = []
    for observation in observations:
        offer = EnquiryDecisionService._supplier_offer(observation, conflict_keys)
        offer.source_description = observation.description_raw
        mapping = current_mappings.get((observation.supplier_id, observation.sku_normalized))
        if mapping is not None:
            offer.supplier_product_id = mapping.id
            candidates = targets.get(mapping.product_id, set())
            offer.identity_status = "unmapped"
            if mapping.mapping_status == "MATCHED" and len(candidates) == 1:
                catalogue_id = next(iter(candidates))
                if catalogue_id in product_ids:
                    offer.catalogue_product_id, offer.identity_status = catalogue_id, "matched"
        result.append(offer)
    return result
