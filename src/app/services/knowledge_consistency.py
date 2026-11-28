"""Resolve only provably equivalent measurements or compatible capability refinements."""
from decimal import Decimal, InvalidOperation

from app.domain.attribute_queries import _convert
from app.domain.specifications import SPEC_KEYS, constraint_evidence


def consistent_assertion(key, assertions):
    if any(row.status == "CONFLICT" for row in assertions):
        return None
    first = assertions[0]
    if all(type(row.value_json) is type(first.value_json) and row.value_json == first.value_json
            and row.unit == first.unit for row in assertions):
        return first
    if key in SPEC_KEYS and all(row.unit == first.unit for row in assertions):
        for candidate in assertions:
            if all(constraint_evidence(key, row.value_json, str(candidate.value_json))[0] == "matched"
                    for row in assertions):
                return candidate
    if all(type(row.value_json) in {int, float, Decimal} for row in assertions):
        try:
            values = [_convert(Decimal(str(row.value_json)), row.unit, first.unit) for row in assertions]
            if all(value is not None and value.is_finite() and value == values[0] for value in values):
                return first
        except (InvalidOperation, ValueError, TypeError):
            pass
    return None
