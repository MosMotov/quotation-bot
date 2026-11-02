"""Compare a per-device monthly workload with a manufacturer's recommended range."""
from decimal import Decimal, InvalidOperation

from app.domain.attribute_queries import _expression

BASE = "recommended_monthly_volume"
WORKLOAD_KEYS = {"monthly_print_volume", BASE, BASE + "_min"}
UNIT = "pages/month/device"


def monthly_volume_check(key, requested, attributes, units, evidence):
    if key not in WORKLOAD_KEYS:
        return None
    lower_key, upper_key = BASE + "_min", BASE + "_max"
    ranged = lower_key in attributes or upper_key in attributes
    if not ranged and key != "monthly_print_volume":
        return None
    actual = ({"min": attributes.get(lower_key), "max": attributes.get(upper_key), "unit": UNIT}
              if ranged else attributes.get(BASE))
    result = {"requirement": key, "requested": requested, "actual": actual, "status": "unknown"}
    if any(evidence.get(name, {}).get("status") == "conflict" for name in (BASE, lower_key, upper_key)):
        return {**result, "status": "conflict"}
    keys = (lower_key, upper_key) if ranged else (BASE,)
    if any(attributes.get(name) is None or (units.get(name) or "").casefold() != UNIT for name in keys):
        return result
    try:
        if any(isinstance(attributes[name], bool) for name in keys):
            raise ValueError("Boolean volume")
        low = Decimal(str(attributes[lower_key])) if ranged else Decimal(0)
        high = Decimal(str(attributes[upper_key if ranged else BASE]))
        if not low.is_finite() or not high.is_finite() or low < 0 or high < low:
            raise ValueError("Invalid recommended volume range")
    except (ValueError, InvalidOperation, TypeError):
        return {**result, "status": "conflict"}
    expression = _expression(requested)
    if expression is None:
        return result
    operator, first, unit, second = expression
    if unit not in (None, UNIT) or operator not in {"=", "range", ">="}:
        return result
    # A customer workload range must fit in full; order quantity never changes device capacity.
    last = second if operator == "range" else first
    matched = low <= first <= last <= high
    return {**result, "status": "pass" if matched else "fail"}
