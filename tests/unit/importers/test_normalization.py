from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.importers.normalization import (
    ParseError,
    json_safe,
    normalize_sku,
    observation_hash,
    parse_stock,
    parse_supplier_b_price,
    parse_supplier_b_timestamp,
)


def test_sku_normalization_preserves_internal_punctuation() -> None:
    assert normalize_sku(" trial-at14_u7.32-512-p3 ") == "TRIAL-AT14_U7.32-512-P3"


def test_supplier_b_text_price_is_decimal() -> None:
    assert parse_supplier_b_price("THB 28,400.00") == Decimal("28400.00")


@pytest.mark.parametrize(
    ("raw", "expected"), [("-", None), ("", None), (None, None), ("25", 25), (0, 0)]
)
def test_stock_parsing_preserves_unknown(raw: object, expected: int | None) -> None:
    assert parse_stock(raw) == expected


def test_negative_stock_is_invalid() -> None:
    with pytest.raises(ParseError, match="stock"):
        parse_stock(-1)


def test_supplier_b_timestamp_is_day_first_bangkok() -> None:
    parsed = parse_supplier_b_timestamp("18/09/2026 09:00:00")
    assert parsed.isoformat() == "2026-09-18T09:00:00+07:00"


def test_hash_is_stable_for_json_safe_values() -> None:
    value = {
        "at": datetime(2026, 9, 18, 9, 0, tzinfo=ZoneInfo("Asia/Bangkok")),
        "cost": Decimal("28400.00"),
        "blank": None,
    }
    assert json_safe(value) == {
        "at": "2026-09-18T09:00:00+07:00",
        "cost": "28400.00",
        "blank": None,
    }
    assert observation_hash(value) == observation_hash(dict(reversed(value.items())))
