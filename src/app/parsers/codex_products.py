import json
import os
import subprocess
import tempfile
from pathlib import Path

from app.importers.vst_source import stable_hash, validate_analysis

VERSION = 'vst-product-attributes-1'
PROMPTS = Path(__file__).resolve().parents[1] / 'prompts'


class CodexProductAnalyser:
    def __init__(self, cli_path='codex', cache_dir='data/vst-analysis', timeout_seconds=600, codex_home=None,
                 attribute_keys=None):
        self.cli_path, self.cache_dir, self.timeout = cli_path, Path(cache_dir), timeout_seconds
        self.codex_home = codex_home
        self.attribute_keys = attribute_keys
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def analyse(self, rows, correction=None):
        prompt = (PROMPTS / 'product_attributes.md').read_text(encoding='utf-8')
        if self.attribute_keys:
            prompt += '\nFor this catalogue identity pass, extract only these keys: ' + ', '.join(self.attribute_keys)
            prompt += '. Omit other attributes in this pass. Preserve every row and all source evidence rules.'
        inputs = [{key: row[key] for key in ('source_id', 'row_hash', 'brand_name', 'product_code', 'product_name', 'raw_values')} for row in rows]
        key = stable_hash({'version': VERSION, 'prompt': prompt, 'rows': inputs,
            **({'correction': correction} if correction is not None else {})})
        cached = self.cache_dir / f'{key}.json'
        if cached.is_file():
            return validate_analysis(rows, json.loads(cached.read_text(encoding='utf-8')))
        rejected = cached.with_suffix('.rejected.json')
        if rejected.is_file():
            try:
                parsed = validate_analysis(rows, json.loads(rejected.read_text(encoding='utf-8')))
            except ValueError:
                if correction is None:
                    response = self._repair(rows, json.loads(rejected.read_text(encoding='utf-8')))
                    cached.write_text(json.dumps(response, ensure_ascii=False), encoding='utf-8')
                    return validate_analysis(rows, response)
            else:
                rejected.replace(cached)
                return parsed
        with tempfile.TemporaryDirectory(prefix='batch-', dir=self.cache_dir) as directory:
            output = Path(directory).resolve() / 'result.json'
            command = [self.cli_path, 'exec', '--model', 'gpt-6.1-sol', '-c', 'model_reasoning_effort="low"',
                '-c', 'web_search="disabled"', '-c', 'features.shell_tool=false',
                '-c', 'approval_policy="never"', '--sandbox', 'read-only', '--skip-git-repo-check',
                '--ephemeral', '--ignore-user-config', '--ignore-rules', '--output-schema',
                str((PROMPTS / 'product_attributes_schema.json').resolve()), '--output-last-message', str(output),
                '--color', 'never', '-']
            environment = {key: value for key, value in os.environ.items() if key in
                {'PATH','PATHEXT','SYSTEMROOT','WINDIR','USERPROFILE','HOMEDRIVE','HOMEPATH','HOME','APPDATA','LOCALAPPDATA','TEMP','TMP','CODEX_HOME'}}
            if self.codex_home:
                environment['CODEX_HOME'] = str(self.codex_home)
            try:
                feedback = '\nCORRECT PREVIOUS VALIDATION ERRORS:\n'+json.dumps(correction,ensure_ascii=False) if correction is not None else ''
                result = subprocess.run(command, input=prompt + '\nReturn compact JSON without indentation.\nSOURCE ROWS:\n' + json.dumps(inputs, ensure_ascii=False)+feedback,
                    encoding='utf-8', text=True, capture_output=True, timeout=self.timeout,
                    cwd=directory, env=environment)
            except subprocess.TimeoutExpired:
                raise ValueError('Codex product analysis timed out; source rows retained, publication refused') from None
            if result.returncode or not output.is_file():
                raise ValueError(f'Codex product analysis failed (exit {result.returncode}); source rows retained')
            response = json.loads(output.read_text(encoding='utf-8'))
            try:
                parsed = validate_analysis(rows, response)
            except ValueError:
                cached.with_suffix('.rejected.json').write_text(json.dumps(response, ensure_ascii=False), encoding='utf-8')
                if correction is not None:
                    raise
                response = self._repair(rows, response)
                parsed = validate_analysis(rows, response)
            temporary = cached.with_suffix('.tmp')
            temporary.write_text(json.dumps(response, ensure_ascii=False), encoding='utf-8')
            temporary.replace(cached)
            return parsed

    def _repair(self, rows, response):
        by_id = {row['source_id']: row for row in rows}
        extracted = response.get('rows', [])
        if len(extracted) != len(rows) or {row.get('source_id') for row in extracted} != set(by_id):
            raise ValueError('Analysis coverage mismatch; source retained, publication refused')
        good, invalid, errors = [], [], []
        for row in extracted:
            try:
                validate_analysis([by_id[row['source_id']]], {'rows':[row]})
            except ValueError as error:
                invalid.append(row)
                errors.append({'source_id':row['source_id'],'error':str(error)})
            else:
                good.append(row)
        repaired = self.analyse([by_id[row['source_id']] for row in invalid],
            correction={'previous_rows':invalid,'validation_errors':errors,
                'instruction':'Correct unsupported values or evidence. Keep every explicit source fact; omit inferred facts.'})
        for row in repaired:
            good.append({'source_id':row['source_id'],'row_hash':row['row_hash'],
                'attributes':[{'key':key,'value_type':row['attribute_definitions'][key]['value_type'],
                    'value_json':json.dumps(value,ensure_ascii=False),'unit':row['attribute_definitions'][key]['unit'],
                    'evidence':row['attribute_evidence'][key]} for key,value in row['attributes'].items()]})
        response = {'rows':good}
        validate_analysis(rows, response)
        return response
