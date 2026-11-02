from decimal import Decimal
import pytest

from app.domain.pricing import TrialPricingPolicy, MarkupPricingPolicy, configured_pricing
from app.config import Settings


def test_round_half_up_pricing() -> None:
    result = TrialPricingPolicy().calculate(Decimal("100.05"), 3)

    assert result.unit_selling_price == Decimal("110.06")
    assert result.line_total == Decimal("330.18")


def test_trial_baseline_pricing() -> None:
    result = TrialPricingPolicy().calculate(Decimal("28400.00"), 20)

    assert result.unit_selling_price == Decimal("31240.00")
    assert result.line_total == Decimal("624800.00")


@pytest.mark.parametrize("percent,unit,total", [("0", "100.05", "300.15"), ("12.5", "112.56", "337.68"),
                                                ("25", "125.06", "375.18")])
def test_configured_markup_rounds_each_unit_before_multiplication(percent, unit, total):
    settings = Settings(_env_file=None, database_url="postgresql://unused", quotation_markup_percent=percent)
    price = configured_pricing(settings).calculate(Decimal("100.05"), 3)
    assert price.unit_selling_price == Decimal(unit)
    assert price.line_total == Decimal(total)


@pytest.mark.parametrize("percent", ["-1", "1001", "NaN", "Infinity"])
def test_invalid_markup_cannot_start_or_create_a_policy(percent):
    with pytest.raises(ValueError):
        Settings(_env_file=None, database_url="postgresql://unused", quotation_markup_percent=percent)
    with pytest.raises(ValueError):
        MarkupPricingPolicy(percent)
