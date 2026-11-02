"""Typed comparison of future catalogue attributes; ambiguous expressions do not match."""
import json
import re
from decimal import Decimal

from app.domain.spec_logic import specification_branches

NUMBER = r'(\d+(?:\.\d+)?)'
UNITS = {'gb': ('bytes', 1024**3), 'mb': ('bytes', 1024**2), 'tb': ('bytes', 1024**4),
    'hz': ('frequency', 1), 'khz': ('frequency', 1000), 'mhz': ('frequency', 1000000),
    'ghz': ('frequency', 1000000000), 'kg': ('mass', 1000), 'g': ('mass', 1),
    'mm': ('length', 1), 'cm': ('length', 10), 'inch': ('length', Decimal('25.4')),
    'va': ('apparent_power',1), 'kva': ('apparent_power',1000),
    'w': ('power',1), 'kw': ('power',1000), 'wh': ('energy',1), 'kwh': ('energy',1000)}


def base_attribute_key(key):
    return re.sub(r'_(?:min|max)$', '', key)


def _expression(value):
    text = ' '.join(str(value).split()).casefold()
    for phrase, operator in [('at least','>='), ('at most','<='), ('อย่างน้อย','>='),
        ('ไม่น้อยกว่า','>='), ('ไม่เกิน','<='), ('มากกว่า','>'), ('น้อยกว่า','<')]:
        text = text.replace(phrase, operator)
    simple = re.fullmatch(r'(>=|<=|>|<|=|≥|≤)?\s*' + NUMBER + r'\s*([a-z/]+)?', text)
    if simple and simple[3] not in {'and', 'or'}:
        return (simple[1] or '=', Decimal(simple[2]), simple[3], None)
    ranged = re.fullmatch(r'(?:between\s+)?' + NUMBER + r'\s*(?:-|and|ถึง)\s*' + NUMBER + r'\s*([a-z/]+)?', text)
    if ranged and Decimal(ranged[1]) <= Decimal(ranged[2]):
        return ('range', Decimal(ranged[1]), ranged[3], Decimal(ranged[2]))
    return None


def _expressions(value):
    simple = _expression(value)
    if simple is not None:
        return [[simple]]
    branches = specification_branches(str(value))
    if branches is None:
        return None
    parsed = [[_expression(atom) for atom in re.split(r'\s+and\s+', branch, flags=re.I)] for branch in branches]
    return parsed if all(atom is not None for branch in parsed for atom in branch) else None


def supported_expression(value):
    text = str(value)
    if re.search(r'[<>≥≤]|\bat least\b|\bat most\b|\bbetween\b|\bthan\b|อย่างน้อย|ไม่น้อยกว่า|ไม่เกิน|มากกว่า|น้อยกว่า', text, re.I):
        return _expressions(value) is not None
    if re.match(r'\s*\(*\s*\d', text) and re.search(r'\b(?:and|or)\b|และ|หรือ|[()]', text, re.I):
        return _expressions(value) is not None
    return True


def _convert(number, source_unit, target_unit):
    source, target = (source_unit or target_unit or '').casefold(), (target_unit or '').casefold()
    if source == target:
        return number
    if source not in UNITS or target not in UNITS or UNITS[source][0] != UNITS[target][0]:
        return None
    return number * Decimal(str(UNITS[source][1])) / Decimal(str(UNITS[target][1]))


def numeric_attribute_status(key, actual, requested, *, unit=None):
    branches = _expressions(requested)
    if branches is None or actual is None or isinstance(actual, bool):
        return 'unknown'
    if unit is None:
        unit = next((suffix for suffix in ('gb','mb','tb','hz','mhz','ghz','kg','mm','dpi','w','wh','va','ppm')
            if base_attribute_key(key).endswith('_' + suffix)), None)
    observed = Decimal(str(actual))
    def matches(expression):
        operator, first, requested_unit, second = expression
        if operator == '=' and key.endswith(('_min', '_max')):
            operator = '>=' if key.endswith('_min') else '<='
        first = _convert(first, requested_unit, unit)
        second = _convert(second, requested_unit, unit) if second is not None else None
        if first is None or (operator == 'range' and second is None):
            return None
        if operator == 'range':
            return first <= observed <= second
        return {'=': observed == first, '>=': observed >= first, '≥': observed >= first,
                '<=': observed <= first, '≤': observed <= first, '>': observed > first, '<': observed < first}[operator]
    statuses = []
    for branch in branches:
        values = [matches(expression) for expression in branch]
        statuses.append('fail' if False in values else 'unknown' if None in values else 'pass')
    return 'pass' if 'pass' in statuses else 'unknown' if 'unknown' in statuses else 'fail'


def compare_attribute(key, actual, requested, *, unit=None):
    if actual is None:
        return False
    if isinstance(actual, bool):
        expected = str(requested).casefold()
        return expected in {'true','false'} and actual == (expected == 'true')
    if isinstance(actual, (int, float, Decimal)):
        return numeric_attribute_status(key, actual, requested, unit=unit) == 'pass'
    if isinstance(actual, list):
        try:
            expected = json.loads(str(requested))
        except ValueError:
            expected = [str(requested)]
        if not isinstance(expected, list):
            expected = [expected]
        return all(str(value).casefold() in {str(entry).casefold() for entry in actual} for value in expected)
    if isinstance(actual, dict):
        try:
            return actual == json.loads(str(requested))
        except ValueError:
            return False
    return ' '.join(str(actual).split()).casefold() == ' '.join(str(requested).split()).casefold()
