"""Persistent product identities independent of catalogue import versions."""
import hashlib
import json
import re
import unicodedata
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import selectinload

from app.importers.normalization import normalize_sku
from app.services.identity_scope import catalogue_identity_scope
from app.persistence.models import (
    CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion, KnowledgeProduct,
    SupplierImport, SupplierObservation, SupplierProduct,
    WorkflowEvent,
)


def identity_for(product):
    brand = " ".join((product.brand or "").split()).casefold()
    model = " ".join((product.model or "").split()).casefold()
    mpn = normalize_sku(product.manufacturer_part_number) if (product.manufacturer_part_number or "").strip() else ""
    basis = "brand_mpn_model" if brand and mpn else "catalogue_sku_brand_model"
    parts = [basis, brand, mpn if brand and mpn else product.sku_normalized, model,
             catalogue_identity_scope(product)]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest(), basis + "_scoped_v2"


def description_identity_keys(product):
    """Only complete brand/MPN descriptions can establish identity, not mentions in prose."""
    brand, mpn = product.brand, product.manufacturer_part_number
    if not brand or not brand.strip() or not mpn or not mpn.strip():
        return set()
    brand, mpn = brand.strip(), mpn.strip()
    prefixes = {brand}
    if product.model and product.model.strip():
        prefixes.add(f"{brand} {product.model.strip()}")
    return {description_key(f"{prefix} {suffix}") for prefix in prefixes
            for suffix in (mpn, f"MPN: {mpn}", f"P/N: {mpn}", f"({mpn})")}


def description_key(value):
    return " ".join((value or "").split()).casefold()


def supplier_identity_signature(observation):
    return (observation.supplier_id, observation.sku_normalized, description_key(observation.description_raw))


def variant_family(product):
    brand = description_key(product.brand)
    mpn = normalize_sku(product.manufacturer_part_number) if (product.manufacturer_part_number or "").strip() else ""
    return (brand, mpn, description_key(product.model)) if brand and mpn else None


def identity_tokens(value):
    return tuple(re.findall(r"[a-z0-9]+|[^\W_a-z0-9]+",
        unicodedata.normalize("NFKC", value or "").casefold()))


def description_suggestion_index(products, links):
    index = {}
    for product in products:
        for value in (product.model, product.manufacturer_part_number):
            tokens = identity_tokens(value)
            if tokens:
                index.setdefault(tokens[0], set()).add((tokens, links[product.id]))
    return index


def suggest_description_products(description, index):
    # Mentions include accessories and bundles: they suggest review, never establish identity.
    tokens = identity_tokens(description)
    matches = set()
    for offset, token in enumerate(tokens):
        for identifier, product_id in index.get(token, ()):
            if tokens[offset:offset + len(identifier)] == identifier:
                matches.add(product_id)
    return matches


def synchronize_identities(session, now):
    # Imports and backfills share this lock so concurrent suppliers cannot create duplicate identities.
    session.execute(text("SELECT pg_advisory_xact_lock(853107192)"))
    products = session.scalars(select(CatalogueProduct).options(
        selectinload(CatalogueProduct.identifiers)).order_by(CatalogueProduct.id)).all()
    identities = {row.identity_key: row for row in session.scalars(select(KnowledgeProduct))}
    link_rows = {row.catalogue_product_id: row for row in session.scalars(select(CatalogueKnowledgeLink))}
    links = {key: row.product_id for key, row in link_rows.items()}
    legacy_groups = {}
    identities_by_id = {row.id: row for row in identities.values()}
    for product in products:
        stable = identities_by_id.get(links.get(product.id))
        if stable is not None and not stable.identity_basis.endswith("_scoped_v2"):
            legacy_groups.setdefault(stable.id, []).append(product)
    retired_ids = set()
    for stable_id, group in legacy_groups.items():
        stable = identities_by_id[stable_id]
        keys = {identity_for(product)[0] for product in group}
        old_key = stable.identity_key
        if len(keys) == 1 and (next(iter(keys)) not in identities or identities[next(iter(keys))].id == stable_id):
            stable.identity_key, stable.identity_basis = identity_for(group[0])
            stable.identity_scope = catalogue_identity_scope(group[0])
            identities.pop(old_key)
            identities[stable.identity_key] = stable
        else:
            # Ambiguous historical facts remain on the old identity, never copied to either variant.
            retired_ids.add(stable_id)
            for product in group:
                links.pop(product.id)
        session.add(WorkflowEvent(entity_type="KNOWLEDGE_PRODUCT", entity_id=stable_id,
            event_type="IDENTITY_SCOPE_RECONCILED", payload_json={"previous_key": old_key,
                "scoped_keys": sorted(keys), "split": stable_id in retired_ids,
                "catalogue_product_ids": [product.id for product in group]}, actor_type="SYSTEM", created_at=now))
    for product in products:
        if product.id in links:
            continue
        key, basis = identity_for(product)
        stable = identities.get(key)
        if stable is None:
            stable = KnowledgeProduct(identity_key=key, identity_basis=basis, brand=product.brand,
                identity_scope=catalogue_identity_scope(product),
                manufacturer_part_number=product.manufacturer_part_number, model=product.model,
                name=product.product_name, category=product.category, created_at=now)
            session.add(stable)
            session.flush()
            identities[key] = stable
        if product.id in link_rows:
            link_rows[product.id].product_id = stable.id
        else:
            session.add(CatalogueKnowledgeLink(catalogue_product_id=product.id, product_id=stable.id))
        links[product.id] = stable.id
    session.flush()

    current = set(session.scalars(select(CatalogueVersion.id).where(CatalogueVersion.is_current.is_(True))))
    candidates = {}
    exact_candidates = {}
    description_candidates = {}
    for product in products:
        if product.catalogue_version_id not in current:
            continue
        codes = {product.sku_normalized}
        exact_candidates.setdefault(product.sku_normalized, set()).add(links[product.id])
        if (product.manufacturer_part_number or "").strip():
            codes.add(normalize_sku(product.manufacturer_part_number))
        codes.update(identifier.identifier_normalized for identifier in product.identifiers)
        for code in codes:
            candidates.setdefault(code, set()).add(links[product.id])
        for description in description_identity_keys(product):
            description_candidates.setdefault(description, set()).add(links[product.id])

    suggestion_index = description_suggestion_index(
        [product for product in products if product.catalogue_version_id in current], links)

    existing = {(row.supplier_id, row.sku_normalized): row
        for row in session.scalars(select(SupplierProduct))}
    reviewed_ids = {row.mapping_evidence.get("observation_id") for row in existing.values()
                    if row.mapping_basis == "manual" and row.product_id is not None and row.mapping_evidence}
    reviewed_sources = {row.id: row for row in session.scalars(select(SupplierObservation).where(
        SupplierObservation.id.in_(reviewed_ids - {None})))}
    observations = session.scalars(select(SupplierObservation).join(SupplierImport,
        SupplierImport.id == SupplierObservation.supplier_import_id)
        .where(SupplierImport.is_current.is_(True))
        .order_by(SupplierObservation.id.desc())).all()
    source_ids = {product.raw_values_json.get('_supplier_observation_id') for product in products
                  if product.raw_values_json.get('_supplier_observation_id')}
    source_rows = {row.id: row for row in session.scalars(select(SupplierObservation).where(
        SupplierObservation.id.in_(source_ids)))}
    source_identities = {links[product.id]: source_rows.get(product.raw_values_json.get('_supplier_observation_id'))
        for product in products if product.raw_values_json.get('_supplier_observation_id')}
    seen = set()
    mapping_changes = []
    counts = {"MATCHED": 0, "PENDING": 0, "CONFLICT": 0}
    families = {row.id: variant_family(row) for row in identities.values()}
    for observation in observations:
        pair = observation.supplier_id, observation.sku_normalized
        if pair in seen:
            continue
        seen.add(pair)
        row = existing.get(pair)
        if row is None:
            row = SupplierProduct(supplier_id=pair[0], sku_normalized=pair[1])
            session.add(row)
        previous = {"product_id": row.product_id, "status": row.mapping_status, "basis": row.mapping_basis,
                    "evidence": row.mapping_evidence}
        identifier_matches = candidates.get(observation.sku_normalized, set())
        description_matches = description_candidates.get(description_key(observation.description_raw), set())
        matches = identifier_matches | description_matches
        exact_matches = exact_candidates.get(observation.sku_normalized, set())
        identifier_families = {families[product_id] for product_id in identifier_matches}
        same_family = len(identifier_families) == 1 and None not in identifier_families
        if exact_matches and (identifier_matches == exact_matches or same_family) and (
                not description_matches or exact_matches <= description_matches):
            matches = exact_matches
        matches = {product_id for product_id in matches if product_id not in source_identities or
            (source_identities[product_id] is not None and
             supplier_identity_signature(source_identities[product_id]) == supplier_identity_signature(observation))}
        row.description = observation.description_raw
        row.latest_observation_id = observation.id
        row.updated_at = now
        if row.mapping_basis == "manual" and row.product_id is not None:
            reviewed = reviewed_sources.get((row.mapping_evidence or {}).get("observation_id"))
            if row.product_id in retired_ids or reviewed is None or supplier_identity_signature(reviewed) != supplier_identity_signature(observation):
                reviewed_product_id = row.product_id
                row.product_id, row.mapping_status = None, "CONFLICT"
                row.mapping_evidence = {**(row.mapping_evidence or {}),
                    "review_invalidated": True, "reviewed_product_id": reviewed_product_id,
                    "changed_observation_id": observation.id,
                    "reason": ("Reviewed product identity split into distinct variants" if reviewed_product_id in retired_ids else
                               "Supplier identity description changed after manual review" if reviewed is not None
                               else "Reviewed supplier identity evidence is unavailable"),
                    "reviewed_description": reviewed.description_raw if reviewed is not None else None,
                    "candidate_product_ids": sorted(matches),
                    "suggested_product_ids": sorted({reviewed_product_id} | suggest_description_products(
                        observation.description_raw, suggestion_index))}
        elif row.mapping_basis != "manual":
            row.product_id = next(iter(matches)) if len(matches) == 1 else None
            row.mapping_status = "MATCHED" if len(matches) == 1 else "CONFLICT" if matches else "PENDING"
            row.mapping_basis = ("exact_identifier" if identifier_matches else
                                 "exact_brand_mpn_description" if description_matches else "unresolved")
            row.mapping_evidence = {"identifier": observation.sku_normalized,
                                    "candidate_product_ids": sorted(matches),
                                    "suggested_product_ids": sorted(suggest_description_products(
                                        observation.description_raw, suggestion_index) - matches),
                                    "identifier_product_ids": sorted(identifier_matches),
                                    "exact_catalogue_sku_product_ids": sorted(exact_matches),
                                    "description_product_ids": sorted(description_matches),
                                    "description_quote": observation.description_raw if description_matches else None}
        updated = {"product_id": row.product_id, "status": row.mapping_status, "basis": row.mapping_basis,
                   "evidence": row.mapping_evidence}
        if previous != updated:
            mapping_changes.append((row, previous, updated))
        counts[row.mapping_status] += 1
    session.flush()
    for row, previous, updated in mapping_changes:
        session.add(WorkflowEvent(entity_type="SUPPLIER_PRODUCT", entity_id=row.id,
            event_type="IDENTITY_SYNCHRONIZED", payload_json={"previous": previous, "current": updated,
                "observation_id": row.latest_observation_id}, actor_type="SYSTEM", created_at=now))
    return {"catalogue_rows": len(products), "linked_catalogue_rows": len(links),
            "stable_products": len(identities), "current_supplier_products": len(seen), **counts}


def main():
    from app.clock import SystemBangkokClock
    from app.config import get_settings
    from app.persistence.db import create_engine_from_settings, create_session_factory
    factory = create_session_factory(create_engine_from_settings(get_settings()))
    with factory.begin() as session:
        print(json.dumps(synchronize_identities(session, SystemBangkokClock().now())))


def mapping_review_token(row):
    state = [row.latest_observation_id, row.product_id, row.mapping_status, row.mapping_basis, row.mapping_evidence]
    return hashlib.sha256(json.dumps(state, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def review_supplier_mapping(factory, clock, supplier_product_id, product_id, *, actor, note, expected_observation_id,
                            expected_mapping_token):
    if not actor.strip() or not note.strip():
        raise ValueError("Mapping review requires a reviewer and evidence note")
    with factory.begin() as session:
        session.execute(text("SELECT pg_advisory_xact_lock(853107192)"))
        row = session.get(SupplierProduct, supplier_product_id, with_for_update=True)
        if row is None or row.latest_observation_id != expected_observation_id:
            raise ValueError("Supplier evidence changed; reload before mapping")
        if mapping_review_token(row) != expected_mapping_token:
            raise ValueError("Supplier mapping changed; reload before mapping")
        observation = session.get(SupplierObservation, row.latest_observation_id)
        snapshot = session.get(SupplierImport, observation.supplier_import_id)
        if not snapshot.is_current:
            raise ValueError("Supplier snapshot is no longer current")
        if product_id is not None:
            current_targets = session.scalars(select(CatalogueKnowledgeLink.catalogue_product_id).join(CatalogueProduct,
                CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id).join(CatalogueVersion,
                CatalogueVersion.id == CatalogueProduct.catalogue_version_id).where(
                CatalogueKnowledgeLink.product_id == product_id, CatalogueVersion.is_current.is_(True))).all()
            if len(current_targets) != 1:
                raise ValueError("Choose a product with one unambiguous current catalogue identity")
        previous = row.product_id
        row.product_id, row.mapping_status = product_id, "MATCHED" if product_id is not None else "PENDING"
        row.mapping_basis, row.updated_at = "manual", clock.now()
        row.mapping_evidence = {"observation_id": observation.id, "note": note, "reviewer": actor,
                                "review_revision": uuid4().hex}
        event = WorkflowEvent(entity_type="SUPPLIER_PRODUCT", entity_id=row.id, event_type="IDENTITY_REVIEWED",
            payload_json={"previous_product_id": previous, "product_id": product_id, **row.mapping_evidence},
            actor_type="OPERATOR", actor_id=actor, created_at=clock.now())
        session.add(event)
        session.flush()
        from app.services.jobs import DurableJobQueue
        from app.services.research_queue import enqueue_product, enqueue_evidence_reevaluations
        queue = DurableJobQueue(factory, clock)
        if product_id is not None:
            enqueue_product(session, queue, session.get(KnowledgeProduct, product_id))
        enqueue_evidence_reevaluations(session, queue, product_id, revision=f"identity-review:{event.id}", supplier_product_id=row.id)
        for changed_id in {previous, product_id} - {None}:
            enqueue_evidence_reevaluations(session, queue, changed_id, revision=f"identity-review:{event.id}")


if __name__ == "__main__":
    main()
