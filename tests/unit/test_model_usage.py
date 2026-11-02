import json
import subprocess
import pytest
from time import perf_counter
from types import SimpleNamespace

from app.parsers.model_usage import collect_model_usage, record_model_usage


def result(*usages):
    return SimpleNamespace(returncode=0, stdout='\n'.join(json.dumps({'type': 'turn.completed', 'usage': usage}) for usage in usages))


def test_usage_keeps_unknown_separate_from_zero_and_never_infers_bill():
    with collect_model_usage() as records:
        record_model_usage('test', 'extract', perf_counter(), result=result(
            {'input_tokens': 12, 'cached_input_tokens': 0, 'output_tokens': 3},
            {'input_tokens': 8, 'cached_input_tokens': 4, 'output_tokens': 2}))
        record_model_usage('test', 'extract', perf_counter(), result=result({'input_tokens': True, 'output_tokens': -1}))
        record_model_usage('test', 'extract', perf_counter(), timed_out=True)
    assert records[0]['tokens'] == {'input_tokens': 20, 'cached_input_tokens': 4, 'output_tokens': 5}
    assert records[0]['reported_turns'] == 2
    assert all(value is None for value in records[1]['tokens'].values())
    assert records[2]['process_outcome'] == 'timeout'
    assert all(row['billed_cost'] is None and row['duration_ms'] >= 0 for row in records)
    assert len({row['execution_id'] for row in records}) == 3


def test_nested_collectors_do_not_leak_source_content_or_usage_between_jobs():
    output = SimpleNamespace(returncode=1, stdout='not json\n[]\n' + json.dumps({'type': 'item.completed', 'secret': 'private source'}))
    with collect_model_usage() as outer:
        with collect_model_usage() as inner:
            record_model_usage('test', 'extract', perf_counter(), result=output)
        assert not outer and len(inner) == 1
        record_model_usage('test', 'verify', perf_counter(), result=result())
    record_model_usage('test', 'outside', perf_counter(), result=result())
    assert len(outer) == 1 and outer[0]['reported_turns'] == 0
    assert 'private source' not in json.dumps(inner)
    assert inner[0]['process_outcome'] == 'failed'


def test_cli_timeout_is_counted_without_inventing_token_usage(monkeypatch):
    from app.parsers.codex_datasheets import CodexDatasheetAnalyser
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('codex', 120)
    monkeypatch.setattr('app.parsers.codex_datasheets.subprocess.run', timeout)
    with collect_model_usage() as records:
        with pytest.raises(ValueError, match='timed out'):
            CodexDatasheetAnalyser().analyse({'model': 'X'}, [{'id': 1, 'text': 'X'}])
    assert len(records) == 1 and records[0]['process_outcome'] == 'timeout'
    assert all(value is None for value in records[0]['tokens'].values())
