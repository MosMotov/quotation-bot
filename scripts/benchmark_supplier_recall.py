"""Read-only known-positive supplier recall with fixed labels, real parsing and no delivery."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from decimal import Decimal, InvalidOperation

from app.config import get_settings
from app.domain.attribute_queries import numeric_attribute_status
from app.parsers.codex_telegram import CodexTelegramParser
from app.persistence.db import create_engine_from_settings, create_session_factory
from scripts.simulate_supplier_enquiries import simulate
from app.domain.catalogue_contract import attribute_value_key


def score(case, result):
    items = result.get('items', [])
    semantic = result.get('quantities_correct', False) and len(items) == len(case['expected_skus'])
    for index, expected in enumerate(case.get('semantic_expectations', [])):
        actual = items[index]['requirements'] if index < len(items) else {}
        for key, value in expected.items():
            observed = actual.get('extra_constraints', {}).get(key[6:]) if key.startswith('extra.') else actual.get(key)
            if isinstance(value, (int, float)):
                try:
                    matched = Decimal(str(observed)) == Decimal(str(value))
                except InvalidOperation:
                    matched = False
            else:
                matched = observed is not None and attribute_value_key(key.removeprefix('extra.'), observed) == attribute_value_key(key.removeprefix('extra.'), value)
            semantic = semantic and matched
    if case.get('exact_ram_gb') and items:
        extra = items[0]['requirements'].get('extra_constraints', {})
        expression = extra.get('installed_ram_gb')
        value = case['exact_ram_gb']
        semantic = semantic and expression is not None and all(
            numeric_attribute_status('installed_ram_gb', observed, expression, unit='GB') == expected
            for observed, expected in ((value, 'pass'), (value * 2, 'fail')))
    if case.get('optional_brand') and items:
        semantic = semantic and not items[0]['requirements'].get('brand')
    counts = {'expected':sum(len(set(skus)) for skus in case['expected_skus']),
        'retrieved':0, 'specification_matched':0, 'eligible':0}
    missing = []
    for index, skus in enumerate(case['expected_skus']):
        expected = set(skus)
        item = items[index] if index < len(items) else {}
        retrieved = set(item.get('retrieved_skus', []))
        recognized = set(item.get('specification_matched_skus', []))
        eligible = {row['sku'] for row in item.get('eligible', [])}
        counts['retrieved'] += len(expected & retrieved)
        counts['specification_matched'] += len(expected & recognized) if semantic else 0
        counts['eligible'] += len(expected & eligible) if semantic else 0
        missing.append({'item':index + 1, 'not_retrieved':sorted(expected-retrieved),
            'not_specification_verified':sorted(expected-recognized), 'not_eligible':sorted(expected-eligible)})
    return {'semantic_checks_passed':bool(semantic), **counts, 'missing':missing}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('output', type=Path)
    cli.add_argument('--cases', type=Path, default=Path('tests/fixtures/supplier_recall_cases.json'))
    cli.add_argument('--replay', type=Path)
    cli.add_argument('--workers', type=int, choices=(1, 2), default=2)
    args = cli.parse_args()
    if args.output.exists():
        cli.error('Choose a new output path; prior measurements are immutable')
    fixture = json.loads(args.cases.read_text(encoding='utf-8'))
    for case in fixture['cases']:
        case['semantic_expectations'] = fixture.get('semantic_expectations', {}).get(case['id'], [])
    saved = {row['id']:row for row in json.loads(args.replay.read_text(encoding='utf-8'))['cases']} if args.replay else {}
    config = get_settings()
    factory = create_session_factory(create_engine_from_settings(config))
    def run(case):
        parser = CodexTelegramParser(config.codex_cli_path, config.codex_timeout_seconds,
            model=config.codex_enquiry_model, reasoning_effort=config.codex_enquiry_reasoning_effort)
        if saved and saved[case['id']]['message'] != case['message']:
            raise ValueError('Replay message changed')
        result = simulate(factory, parser, case, saved[case['id']]['plan'] if saved else None)
        return {**result, 'recall':score(case, result)}
    report = {'label_basis':fixture['label_basis'], 'read_only':True, 'messages_sent':False, 'jobs_queued':False,
        'parser_replay':bool(saved), 'cases':[]}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(run, case):case for case in fixture['cases']}
        for future in as_completed(futures):
            try:
                row = future.result()
            except Exception as exc:
                row = {**futures[future], 'error':type(exc).__name__, 'recall':score(futures[future], {})}
            report['cases'].append(row)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps({'id':row['id'], 'recall':row['recall'], 'error':row.get('error')}), flush=True)
    totals = {key:sum(row['recall'][key] for row in report['cases'])
        for key in ('expected','retrieved','specification_matched','eligible')}
    report['summary'] = {**totals, 'rates':{key:totals[key]/totals['expected'] if totals['expected'] else None
        for key in ('retrieved','specification_matched','eligible')},
        'semantic_cases_passed':sum(row['recall']['semantic_checks_passed'] for row in report['cases']),
        'cases':len(report['cases'])}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report['summary']), flush=True)


if __name__ == '__main__':
    main()
