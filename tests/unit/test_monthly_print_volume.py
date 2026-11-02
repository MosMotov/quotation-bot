import pytest

from app.clock import TRIAL_NOW
from app.domain.matching import select_offer
from app.domain.schemas import RequirementSet
from tests.unit.test_matching import product, offer


def evaluate(requested, *, minimum=500, maximum=5000, quantity=2, key="monthly_print_volume", units=None, evidence=None):
    attributes = {"recommended_monthly_volume_min": minimum, "recommended_monthly_volume_max": maximum}
    printer = product(category="Printer", attributes=attributes, attribute_units=units or {
        name: "pages/month/device" for name in attributes}, knowledge_evidence=evidence or {})
    req = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=quantity,
        extra_constraints={key: requested})
    return select_offer(req, [printer], [offer(stock_qty=10)], TRIAL_NOW)


@pytest.mark.parametrize("requested,status", [("3000 pages/month/device", "pass"),
    ("500 pages/month/device", "pass"), ("5000 pages/month/device", "pass"),
    ("6000 pages/month/device", "fail"), ("300 pages/month/device", "fail"),
    ("2000-4000 pages/month/device", "pass"), ("2000-6000 pages/month/device", "fail"),
    ("3000 pages/year/device", "unknown")])
def test_workload_fits_entire_recommended_range(requested, status):
    result = evaluate(requested)
    check = result.candidates[0].validation_details["requirement_checks"][0]
    assert check["status"] == status
    assert check["actual"] == {"min": 500, "max": 5000, "unit": "pages/month/device"}
    assert (result.selected is not None) == (status == "pass")


def test_order_quantity_does_not_multiply_per_device_workload():
    assert evaluate("3000 pages/month/device", quantity=2).selected is not None
    assert evaluate("3000 pages/month/device", quantity=10).selected is not None


def test_legacy_workload_key_uses_range_not_lower_endpoint():
    assert evaluate("3000 pages/month/device", key="recommended_monthly_volume_min").selected is not None


@pytest.mark.parametrize("kwargs,status", [({"minimum": None}, "unknown"),
    ({"maximum": None}, "unknown"), ({"minimum": 6000}, "conflict"),
    ({"maximum": True}, "conflict"), ({"maximum": float("inf")}, "conflict"),
    ({"evidence": {"recommended_monthly_volume_min": {"status": "conflict"}}}, "conflict"),
    ({"units": {"recommended_monthly_volume_min": "pages/month/device", "recommended_monthly_volume_max": "pages/year/device"}}, "unknown")])
def test_incomplete_or_contradictory_ranges_never_pass(kwargs, status):
    result = evaluate("3000 pages/month/device", **kwargs)
    assert result.selected is None
    assert result.candidates[0].validation_details["requirement_checks"][0]["status"] == status


def test_workload_can_use_explicit_scalar_recommended_capacity():
    printer = product(category="Printer", attributes={"recommended_monthly_volume": 5000},
        attribute_units={"recommended_monthly_volume": "pages/month/device"})
    req = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"monthly_print_volume": "3000 pages/month/device"})
    assert select_offer(req, [printer], [offer()], TRIAL_NOW).selected is not None
