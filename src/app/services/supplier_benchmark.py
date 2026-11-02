"""Read-only supplier search snapshots and independently reviewed recall scoring."""
from hashlib import sha256
import json

from sqlalchemy import select

from app.domain.catalogue_contract import normalize_requirements
from app.domain.matching import select_offer
from app.domain.pricing import configured_pricing
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, CatalogueVersion
from app.services.decisions import EnquiryDecisionService
from app.services.knowledge_rollout import mode_for
from app.services.supplier_catalogue import supplier_offers


def snapshot_hash(snapshot):
    return sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def capture_snapshot(session, scenarios, now):
    version = session.scalar(select(CatalogueVersion).where(CatalogueVersion.is_current.is_(True)))
    if version is None:
        raise ValueError('No current catalogue')
    products = session.scalars(select(CatalogueProduct).where(
        CatalogueProduct.catalogue_version_id == version.id).order_by(CatalogueProduct.id)).all()
    context = EnquiryDecisionService._catalogue_context(session, version.id)
    pricing = configured_pricing()
    inventory = supplier_offers(session, products, include_unmapped=True, use_knowledge=True)
    cases = {}
    for name, values in scenarios.items():
        requirement = normalize_requirements(RequirementSet.model_validate(values), context)
        pool = EnquiryDecisionService._query_catalogue(session, version.id, requirement)
        categories = {row.category for row in pool}
        mode = mode_for(requirement.category or (next(iter(categories)) if len(categories) == 1 else None))
        result = select_offer(requirement,
            EnquiryDecisionService._catalogue_offers(session, pool, use_knowledge=mode == 'active'),
            supplier_offers(session, pool, exact_sku=requirement.exact_sku,
                include_unmapped=requirement.request_type.value != 'EXACT_SKU', use_knowledge=mode == 'active'), now,
            pricing=pricing)
        cases[name] = {'requirements': requirement.model_dump(mode='json'), 'mode': mode,
            'result': result.model_dump(mode='json')}
    return {'version': 1, 'evaluated_at': now.isoformat(), 'catalogue_version_id': version.id,
        'configured_markup_percent': str(pricing.markup_percent),
        'scope': 'normalized_requirements_supplier_observations',
        'products': [row.model_dump(mode='json') for row in
            EnquiryDecisionService._catalogue_offers(session, products, use_knowledge=True)],
        'supplier_offers': [row.model_dump(mode='json') for row in sorted(inventory, key=lambda row: row.id)],
        'cases': cases}


def review_template(snapshot):
    return {'snapshot_sha256': snapshot_hash(snapshot), 'reviewer': '', 'cases': {
        name: [{'supplier_observation_id': row['id'], 'expected_candidate': None,
                'expected_eligible': None, 'evidence': ''} for row in snapshot['supplier_offers']]
        for name in snapshot['cases']}}


def score_snapshot(snapshot, review):
    if not snapshot.get('cases'):
        raise ValueError('A benchmark must contain at least one case')
    if review.get('snapshot_sha256') != snapshot_hash(snapshot):
        raise ValueError('Review does not belong to this snapshot')
    if not isinstance(review.get('reviewer'), str) or not review['reviewer'].strip():
        raise ValueError('Independent reviewer attribution is required')
    if set(review.get('cases', {})) != set(snapshot['cases']):
        raise ValueError('Review must cover exactly the captured cases')
    universe = {row['id'] for row in snapshot['supplier_offers']}
    results = {}
    for name, case in snapshot['cases'].items():
        labels = review['cases'][name]
        ids = [row['supplier_observation_id'] for row in labels]
        if len(ids) != len(set(ids)) or set(ids) != universe:
            raise ValueError('Each case must review every supplier observation exactly once')
        for row in labels:
            if any(type(row.get(key)) is not bool for key in ('expected_candidate', 'expected_eligible')):
                raise ValueError('Unreviewed or uncertain labels cannot produce a recall score')
            if row['expected_eligible'] and not row['expected_candidate']:
                raise ValueError('An eligible offer must also be an expected candidate')
            if not isinstance(row.get('evidence'), str) or not row['evidence'].strip():
                raise ValueError('Each label requires independent evidence or a review reason')
        actual = case['result']['candidates']
        found = {row['supplier_observation_id'] for row in actual}
        if not found <= universe:
            raise ValueError('Search returned an observation outside the captured inventory')
        eligible = {row['supplier_observation_id'] for row in actual if row['is_eligible']}
        expected = {row['supplier_observation_id'] for row in labels if row['expected_candidate']}
        expected_eligible = {row['supplier_observation_id'] for row in labels if row['expected_eligible']}
        results[name] = {'expected_candidates': len(expected), 'retrieved_expected_candidates': len(expected & found),
            'candidate_recall': len(expected & found) / len(expected) if expected else None,
            'missing_candidate_ids': sorted(expected - found),
            'expected_eligible': len(expected_eligible),
            'eligible_recall': len(expected_eligible & eligible) / len(expected_eligible) if expected_eligible else None,
            'missing_eligible_ids': sorted(expected_eligible - eligible),
            'false_eligible_ids': sorted(eligible - expected_eligible)}
    return {'snapshot_sha256': snapshot_hash(snapshot), 'reviewer': review['reviewer'],
        'scope': snapshot['scope'], 'cases': results,
        'passed': all(not row['missing_candidate_ids'] and not row['missing_eligible_ids']
            and not row['false_eligible_ids'] for row in results.values())}
