"""Immutable counts for one supplier evaluation, not a semantic recall score."""
from sqlalchemy import select, tuple_

from app.persistence.models import Job, WorkflowEvent
from app.parsers.model_usage import TOKEN_KEYS


def supplier_search_metrics(candidates, *, catalogue_count, mode, elapsed_ms):
    gaps, tracked, review, job_ids = 0, 0, 0, set()
    for candidate in candidates:
        details = candidate.validation_details
        checks = details.get("requirement_checks", [])
        research = details.get("knowledge_research", {})
        needs_evidence = (any(row["status"] in {"unknown", "conflict"} for row in checks)
                          and not any(row["status"] == "fail" for row in checks))
        identity_review = research.get("status") == "IDENTITY_REVIEW_REQUIRED"
        gaps += needs_evidence
        review += identity_review
        tracked += needs_evidence and bool(research.get("job_id") or identity_review)
        if research.get("job_id"):
            job_ids.add(research["job_id"])
    return {
        "version": 1, "mode": mode, "evaluation_ms": round(elapsed_ms, 3),
        "catalogue_products": catalogue_count, "supplier_candidates": len(candidates),
        "supplier_count": len({row.supplier_id for row in candidates}),
        "eligible_candidates": sum(row.is_eligible for row in candidates),
        "unmapped_candidates": sum(row.catalogue_product_id is None for row in candidates),
        "evidence_gap_candidates": gaps, "identity_review_candidates": review,
        "untracked_evidence_gap_candidates": gaps - tracked, "research_job_ids": sorted(job_ids),
    }


def comparison_research_usage(session, metrics):
    """Live observed usage of linked shared runs; never allocate it as a customer bill."""
    if metrics is None:
        return None
    ids = set(metrics.get('research_job_ids', []))
    jobs = session.scalars(select(Job).where(Job.id.in_(ids),
        Job.entity_type == 'KNOWLEDGE_PRODUCT', Job.job_type == 'DISCOVER_PRODUCT_DOCUMENTS')).all()
    pairs = {(job.entity_id, job.payload_json['run_key']) for job in jobs if job.payload_json.get('run_key')}
    groups, seen, discovery, discovery_seen = {}, set(), {}, set()
    events = session.scalars(select(WorkflowEvent).where(
        WorkflowEvent.entity_type == 'KNOWLEDGE_PRODUCT',
        WorkflowEvent.event_type.in_(['RESEARCH_MODEL_USAGE', 'RESEARCH_DISCOVERY_USAGE']),
        tuple_(WorkflowEvent.entity_id, WorkflowEvent.payload_json['run_key'].astext).in_(pairs))
        .order_by(WorkflowEvent.id)).all() if pairs else []
    for event in events:
        if event.event_type == 'RESEARCH_DISCOVERY_USAGE':
            call = event.payload_json
            execution_id = call.get('execution_id') or f'{event.id}'
            if execution_id in discovery_seen:
                continue
            discovery_seen.add(execution_id)
            provider = call.get('provider', 'unknown')
            group = discovery.setdefault(provider, {'provider': provider, 'attempts': 0,
                'failed_attempts': 0, 'duration_ms': 0})
            group['attempts'] += 1
            group['failed_attempts'] += call.get('status') != 'completed'
            group['duration_ms'] += call['duration_ms']
            continue
        for index, call in enumerate(event.payload_json.get('executions', [])):
            execution_id = call.get('execution_id') or f'{event.id}:{index}'
            if execution_id in seen:
                continue
            seen.add(execution_id)
            key = (call['model'], call['operation'])
            group = groups.setdefault(key, {'model': key[0], 'operation': key[1], 'calls': 0,
                'unsuccessful_calls': 0, 'duration_ms': 0,
                'tokens': {name: {'known_total': 0, 'missing_calls': 0} for name in TOKEN_KEYS}})
            group['calls'] += 1
            group['unsuccessful_calls'] += call.get('process_outcome') != 'completed'
            group['duration_ms'] += call['duration_ms']
            for name in TOKEN_KEYS:
                value = call.get('tokens', {}).get(name)
                if type(value) is int and value >= 0:
                    group['tokens'][name]['known_total'] += value
                else:
                    group['tokens'][name]['missing_calls'] += 1
    return {'linked_runs': len(pairs), 'missing_jobs': len(ids) - sum(bool(job.payload_json.get('run_key')) for job in jobs),
        'observed_calls': len(seen), 'groups': [groups[key] for key in sorted(groups)],
        'discovery': [discovery[key] for key in sorted(discovery)],
        'billed_cost': None, 'scope': 'shared_research_runs'}
