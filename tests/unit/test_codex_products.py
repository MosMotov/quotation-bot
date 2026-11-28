import json
from pathlib import Path
from types import SimpleNamespace

from app.parsers.codex_products import CodexProductAnalyser


def test_codex_analysis_is_cached_and_uses_explicit_auth_home(monkeypatch, tmp_path):
    rows = [dict(source_id='Sheet:2', row_hash='a'*64, brand_name='Lenovo',
        product_code='PART', product_name='Notebook', raw_values={})]
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        assert kwargs['env']['CODEX_HOME'] == 'existing-auth-home'
        assert 'OPENAI_API_KEY' not in kwargs['env']
        assert '--sandbox' in command and command[command.index('--sandbox')+1] == 'read-only'
        assert command[command.index('--model') + 1] == 'gpt-6.1-sol'
        assert 'features.shell_tool=false' in command and 'web_search="disabled"' in command
        output = Path(command[command.index('--output-last-message')+1])
        output.write_text(json.dumps({'rows':[{'source_id':'Sheet:2', 'row_hash':'a'*64,
            'attributes':[{'key':'brand','value_type':'text','value_json':'"Lenovo"',
                'unit':None,'evidence':'Lenovo'}]}]}), encoding='utf-8')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('app.parsers.codex_products.subprocess.run', run)
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-be-forwarded')
    analyser = CodexProductAnalyser(cache_dir=tmp_path, codex_home='existing-auth-home')
    assert analyser.analyse(rows) == analyser.analyse(rows)
    assert len(calls) == 1
    scoped = CodexProductAnalyser(cache_dir=tmp_path, codex_home='existing-auth-home', attribute_keys=('brand',))
    scoped.analyse(rows)
    assert len(calls) == 2


def test_codex_repair_reanalyses_only_invalid_rows(monkeypatch, tmp_path):
    rows = [dict(source_id=f'Sheet:{index}',row_hash='a'*64,brand_name='Lenovo',
        product_code=f'PART{index}',product_name='RAM 32GB',raw_values={}) for index in (2,3)]
    calls = []
    def run(command, **kwargs):
        calls.append(kwargs['input'])
        if len(calls) == 1:
            result = {'rows':[{'source_id':row['source_id'],'row_hash':row['row_hash'],
                'attributes':[{'key':'installed_ram_gb','value_type':'number',
                    'value_json':'64' if index else '32','unit':'GB','evidence':'RAM 32GB'}]}
                for index,row in enumerate(rows)]}
        else:
            assert 'CORRECT PREVIOUS VALIDATION ERRORS' in kwargs['input']
            assert 'PART2' not in kwargs['input']
            result = {'rows':[{'source_id':'Sheet:3','row_hash':'a'*64,'attributes':[
                {'key':'installed_ram_gb','value_type':'number','value_json':'32','unit':'GB','evidence':'RAM 32GB'}]}]}
        Path(command[command.index('--output-last-message')+1]).write_text(json.dumps(result),encoding='utf-8')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('app.parsers.codex_products.subprocess.run', run)
    analyser = CodexProductAnalyser(cache_dir=tmp_path)
    assert [row['attributes']['installed_ram_gb'] for row in analyser.analyse(rows)] == [32,32]
    assert len(calls) == 2
    analyser.analyse(rows)
    assert len(calls) == 2
