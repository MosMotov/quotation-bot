import pytest

from app.parsers.codex_datasheet_verifier import FactVerdict, supported


def verdict(**changes):
    return FactVerdict.model_validate({"assertion_id": 1, "exact_model": True, "brand_supported": True,
        "value_supported": True, "unit_supported": True, "scope_supported": True,
        "verified_value": 5000, "verified_unit": "pages/month/device",
        "quote": "Recommended monthly volume: 5,000 pages", "reason": "Explicit model specification", **changes})


FACT = {"key": "recommended_monthly_volume", "value": 5000, "unit": "pages/month/device"}
SOURCE = "Example P100. Recommended monthly volume: 5,000 pages. Maximum monthly duty cycle: 50,000 pages."


def test_numeric_evidence_with_thousands_separator_is_supported():
    assert supported(verdict(), FACT, SOURCE)


@pytest.mark.parametrize("changes", [{"exact_model": False}, {"brand_supported": False}, {"scope_supported": False},
    {"unit_supported": False}, {"verified_value": True}, {"verified_value": 6000},
    {"verified_unit": "pages/year/device"}, {"quote": "Invented monthly specification 5000"}])
def test_incomplete_or_mismatched_verification_never_passes(changes):
    assert not supported(verdict(**changes), FACT, SOURCE)


def test_duty_cycle_cannot_be_approved_as_recommended_volume_even_if_model_agrees():
    fact = {**FACT, "value": 50000}
    assert not supported(verdict(verified_value=50000, quote="Maximum monthly duty cycle: 50,000 pages"), fact, SOURCE)


def test_model_number_is_not_numeric_spec_evidence():
    fact = {"key": "capacity", "value": 100, "unit": None}
    assert not supported(verdict(verified_value=100, verified_unit=None, quote="Model P100"), fact, "Model P100")


@pytest.mark.parametrize("source,value,unit,expected", [
    ("Memory 1x 32GB SODIMM", 32, "GB", True), ("Battery 48Wh", 48, "Wh", True),
    ("SSD 512GB", 512, "GB", True), ("SKU ABC-512GB", 512, "GB", False),
    ("Memory 2x16GB", 16, "GB", False), ("Link 32Gb", 32, "GB", False),
    ("Drive 512GB/s", 512, "GB", False)])
def test_attached_units_require_a_whole_measurement(source, value, unit, expected):
    fact = {"key": "capacity", "value": value, "unit": unit}
    assert supported(verdict(verified_value=value, verified_unit=unit, quote=source), fact, source) == expected
