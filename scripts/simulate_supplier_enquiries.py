"""Real natural-language parsing and read-only supplier evaluation, without delivery or queued jobs."""
import argparse
import json
from pathlib import Path
from time import perf_counter

from sqlalchemy import select, text

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.domain.catalogue_contract import normalize_requirements
from app.domain.matching import missing_requirement_fields, select_offer
from app.domain.pricing import configured_pricing
from app.domain.schemas import RequirementSet
from app.parsers.codex_telegram import CodexTelegramParser
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.persistence.models import CatalogueVersion
from app.services.decisions import EnquiryDecisionService
from app.services.knowledge_rollout import mode_for
from app.services.supplier_catalogue import supplier_offers
from app.services.supplier_second_pass import second_pass


def simulate(factory, parser, case, saved_plan=None):
    started = perf_counter()
    with factory() as session:
        session.execute(text('SET TRANSACTION READ ONLY'))
        version = session.scalar(select(CatalogueVersion.id).where(CatalogueVersion.is_current.is_(True),
            CatalogueVersion.status == 'COMPLETED'))
        if version is None:
            raise ValueError('No completed current catalogue')
        context = EnquiryDecisionService._catalogue_context(session, version, query_text=case['message'])
    plan = saved_plan or parser.interpret({'message': case['message'], 'catalogue_context': context})
    items = []
    with factory() as session:
        session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        for raw in plan['requirements']:
            req = normalize_requirements(RequirementSet.model_validate(raw), context)
            missing = missing_requirement_fields(req)
            item = {'requirements': req.model_dump(mode='json'), 'missing': missing}
            items.append(item)
            if missing:
                item['status'] = 'NEEDS_CLARIFICATION'
                continue
            products = EnquiryDecisionService._query_catalogue(session, version, req)
            categories = {p.category for p in products}
            mode = mode_for(req.category or (next(iter(categories)) if len(categories) == 1 else None))
            from app.services.supplier_retrieval import expand_supplier_retrieval
            retrieval = {"status": "DISABLED", "added_ids": [], "channels": []}
            if mode == 'active':
                products, retrieval = expand_supplier_retrieval(session, version, req, products)
            def evaluate(pool):
                return select_offer(req, EnquiryDecisionService._catalogue_offers(session, pool,
                    use_knowledge=mode == 'active'), supplier_offers(session, pool, exact_sku=req.exact_sku,
                    include_unmapped=req.request_type.value != 'EXACT_SKU', use_knowledge=mode == 'active'),
                    SystemBangkokClock().now(), pricing=configured_pricing())
            first = evaluate(products)
            products, result, audit = second_pass(session, version, req, products, first,
                evaluate, enabled=mode == 'active')
            eligible = {c.catalogue_product_id for c in result.candidates if c.is_eligible}
            recognized = {c.catalogue_product_id for c in result.candidates
                if c.validation_details.get('specification_status') == 'pass'}
            pending = [c for c in result.candidates
                if any(k['status'] in {'unknown', 'conflict'} for k in c.validation_details.get('requirement_checks', []))
                and not any(k['status'] == 'fail' for k in c.validation_details.get('requirement_checks', []))]
            item.update(status=result.status, catalogue_only_sku=result.catalogue_only_sku,
                first_status=first.status, second_pass=audit, retrieval=retrieval,
                supplier_candidates=len(result.candidates), pending_evidence=len(pending),
                retrieved_skus=sorted({p.sku_normalized for p in products}),
                specification_matched_skus=sorted({p.sku_normalized for p in products if p.id in recognized}),
                pending_keys=sorted({k['requirement'] for c in pending
                    for k in c.validation_details.get('requirement_checks', []) if k['status'] in {'unknown','conflict'}}),
                eligible=[{'id':p.id, 'sku':p.sku_normalized, 'model':p.model} for p in products if p.id in eligible])
    return {**case, 'plan':plan, 'items':items,
        'quantities_correct':[i['requirements']['quantity'] for i in items] == case['quantities'],
        'seconds':round(perf_counter() - started, 3)}


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('cases', type=Path)
    args.add_argument('output', type=Path)
    args.add_argument('--replay', type=Path, help='Reuse saved real parser plans; no new model calls')
    options = args.parse_args()
    if options.output.exists():
        args.error('Output already exists; choose a new evidence file')
    config = get_settings()
    factory = create_session_factory(create_engine_from_settings(config))
    parser = CodexTelegramParser(config.codex_cli_path, config.codex_timeout_seconds,
        model=config.codex_enquiry_model, reasoning_effort=config.codex_enquiry_reasoning_effort)
    saved = {c['id']:c for c in json.loads(options.replay.read_text(encoding='utf-8'))['cases']} if options.replay else {}
    report = {'read_only':True, 'messages_sent':False, 'jobs_queued':False,
        'parser_replay':bool(saved), 'cases':[]}
    for case in json.loads(options.cases.read_text(encoding='utf-8')):
        if saved and saved[case['id']]['message'] != case['message']:
            raise ValueError('Replay message differs from original')
        try:
            result = simulate(factory, parser, case, saved[case['id']]['plan'] if saved else None)
        except Exception as exc:
            result = {**case, 'error':type(exc).__name__}
        report['cases'].append(result)
        options.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'id':case['id'], 'quantities_correct':result.get('quantities_correct'),
            'status':[i['status'] for i in result.get('items',[])], 'error':result.get('error')}, ensure_ascii=True), flush=True)


if __name__ == '__main__':
    main()
