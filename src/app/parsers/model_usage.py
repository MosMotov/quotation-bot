"""Collect observed CLI usage without storing prompts, outputs or credentials."""
import json
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from uuid import uuid4

_collector = ContextVar('model_usage_collector', default=None)
TOKEN_KEYS = ('input_tokens', 'cached_input_tokens', 'output_tokens')


def run_model_command(model, operation, *args, **kwargs):
    started, result, timed_out = perf_counter(), None, False
    try:
        result = subprocess.run(*args, **kwargs)
        return result
    except subprocess.TimeoutExpired:
        timed_out = True
        raise
    finally:
        record_model_usage(model, operation, started, result=result, timed_out=timed_out)


@contextmanager
def collect_model_usage():
    records = []
    token = _collector.set(records)
    try:
        yield records
    finally:
        _collector.reset(token)


def record_model_usage(model, operation, started, *, result=None, timed_out=False):
    records = _collector.get()
    if records is None:
        return
    turns = []
    for line in (getattr(result, 'stdout', '') or '').splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict) or event.get('type') != 'turn.completed':
            continue
        usage = event.get('usage')
        turns.append({key: usage.get(key) if isinstance(usage, dict)
            and type(usage.get(key)) is int and usage[key] >= 0 else None for key in TOKEN_KEYS})
    totals = {key: sum(turn[key] for turn in turns) if turns and all(turn[key] is not None for turn in turns)
              else None for key in TOKEN_KEYS}
    records.append({'execution_id': uuid4().hex, 'model': model, 'operation': operation,
        'duration_ms': round((perf_counter() - started) * 1000, 3),
        'process_outcome': 'timeout' if timed_out else 'completed' if result is not None and result.returncode == 0 else 'failed',
        'exit_code': getattr(result, 'returncode', None), 'reported_turns': len(turns),
        'tokens': totals, 'billed_cost': None, 'cost_status': 'not_reported'})
