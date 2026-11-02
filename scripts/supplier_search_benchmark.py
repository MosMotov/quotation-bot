"""Capture: scenarios.json output-dir. Score: --score snapshot.json review.json output.json."""
import argparse
import json
from pathlib import Path

from sqlalchemy import text

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.services.supplier_benchmark import capture_snapshot, review_template, score_snapshot


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value):
    with Path(path).open('x', encoding='utf-8') as output:
        json.dump(value, output, ensure_ascii=False, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--score', action='store_true')
    parser.add_argument('paths', nargs='+')
    args = parser.parse_args()
    if args.score:
        if len(args.paths) != 3:
            parser.error('--score requires snapshot, review and output paths')
        result = score_snapshot(read(args.paths[0]), read(args.paths[1]))
        write(args.paths[2], result)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['passed'] else 1
    if len(args.paths) != 2:
        parser.error('capture requires scenarios and output directory')
    scenarios = read(args.paths[0])
    if not isinstance(scenarios, dict) or not scenarios:
        parser.error('scenarios must be a nonempty object keyed by case name')
    destination = Path(args.paths[1])
    destination.mkdir(parents=True, exist_ok=False)
    factory = create_session_factory(create_engine_from_settings(get_settings()))
    with factory() as session:
        session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        snapshot = capture_snapshot(session, scenarios, SystemBangkokClock().now())
    write(destination / 'snapshot.json', snapshot)
    write(destination / 'review.json', review_template(snapshot))
    print(json.dumps({'cases': len(snapshot['cases']), 'observations': len(snapshot['supplier_offers']),
        'read_only': True, 'output': str(destination), 'review_status': 'unreviewed'}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
