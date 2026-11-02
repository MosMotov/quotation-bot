from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from app.domain.schemas import PriceCalculation

CENT = Decimal("0.01")


class PricingPolicy(Protocol):
    def calculate(self, cost: Decimal, quantity: int) -> PriceCalculation: ...


class MarkupPricingPolicy:
    def __init__(self, markup_percent=Decimal("10")):
        self.markup_percent = Decimal(str(markup_percent))
        if not self.markup_percent.is_finite() or not 0 <= self.markup_percent <= 1000:
            raise ValueError("markup percent must be between 0 and 1000")

    def calculate(self, cost: Decimal, quantity: int) -> PriceCalculation:
        if not cost.is_finite() or cost <= 0:
            raise ValueError("cost must be positive")
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        unit_sell = (cost * (1 + self.markup_percent / 100)).quantize(CENT, rounding=ROUND_HALF_UP)
        line_total = (unit_sell * Decimal(quantity)).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        return PriceCalculation(unit_selling_price=unit_sell, line_total=line_total)


class TrialPricingPolicy(MarkupPricingPolicy):
    """Retain the 10% default for the synthetic trial contract."""


def configured_pricing(settings=None):
    from app.config import get_settings

    return MarkupPricingPolicy((settings or get_settings()).quotation_markup_percent)
