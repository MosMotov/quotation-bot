"""Bounded alternatives of explicit field comparisons; no expression execution."""
import re

from app.domain.catalogue_contract import attribute_key
from app.domain.spec_logic import specification_branches

CONFIGURATION_KEYS = {'configuration_alternatives', 'memory_storage_configuration'}


def configuration_branches(requested):
    branches = specification_branches(requested) if isinstance(requested, str) else None
    if branches is None:
        return None
    constraints = []
    for branch in branches:
        fields = {}
        for atom in re.split(r'\s+and\s+', branch, flags=re.I):
            match = re.fullmatch(r'([a-zA-Z][a-zA-Z0-9_]*)\s*(>=|<=|>|<|=|≥|≤)\s*(.+)', atom)
            if not match or attribute_key(match[1]) in CONFIGURATION_KEYS:
                return None
            field = attribute_key(match[1])
            value = ('' if match[2] == '=' else match[2] + ' ') + match[3]
            fields[field] = f'({fields[field]}) AND ({value})' if field in fields else value
        constraints.append(fields)
    return constraints


def configuration_check(key, requested, evaluate):
    result = {'requirement': key, 'requested': requested, 'actual': None,
        'status': 'unknown', 'missing_requirements': [], 'alternatives': []}
    constraints = configuration_branches(requested)
    if constraints is None:
        result['explanation'] = 'Configuration alternatives require explicit grouped field comparisons'
        return result
    statuses, missing = [], set()
    for fields in constraints:
        checks = evaluate(fields)
        result['alternatives'].append(checks)
        states = {check['status'] for check in checks}
        state = 'fail' if 'fail' in states else 'unknown' if 'unknown' in states else 'conflict' if 'conflict' in states else 'pass'
        statuses.append(state)
        if state in {'unknown', 'conflict'}:
            missing.update(check['requirement'] for check in checks if check['status'] in {'unknown', 'conflict'})
    result['status'] = 'pass' if 'pass' in statuses else 'unknown' if 'unknown' in statuses else 'conflict' if 'conflict' in statuses else 'fail'
    result['missing_requirements'] = sorted(missing) if result['status'] in {'unknown', 'conflict'} else []
    return result
