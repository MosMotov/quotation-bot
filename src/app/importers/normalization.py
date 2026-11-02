from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256
from typing import Any

from app.clock import BANGKOK


class ParseError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def raw_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def normalize_sku(value: Any) -> str:
    normalized = "" if value is None else str(value).strip().upper()
    if not normalized:
        raise ParseError("MISSING_SKU", "SKU is required")
    return normalized


def _decimal(value: Any, *, strip_thb: bool = False) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ParseError("INVALID_PRICE", "price must be a positive number")
    text_value = str(value).strip()
    if strip_thb and text_value.upper().startswith("THB"):
        text_value = text_value[3:].strip()
    text_value = text_value.replace(",", "")
    try:
        parsed = Decimal(text_value)
    except (InvalidOperation, ValueError) as exc:
        raise ParseError("INVALID_PRICE", "price must be a positive number") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise ParseError("INVALID_PRICE", "price must be a positive number")
    return parsed.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def parse_supplier_a_price(value: Any) -> Decimal:
    return _decimal(value)


def parse_supplier_b_price(value: Any) -> Decimal:
    return _decimal(value, strip_thb=True)


def parse_stock(value: Any) -> int | None:
    if value is None or (isinstance(value, str) and value.strip() in {"", "-"}):
        return None
    if isinstance(value, bool):
        raise ParseError("INVALID_STOCK", "stock must be a non-negative integer")
    try:
        parsed = int(str(value).strip())
    except (ValueError, TypeError) as exc:
        raise ParseError(
            "INVALID_STOCK", "stock must be a non-negative integer"
        ) from exc
    if str(parsed) != str(value).strip() and not isinstance(value, int):
        raise ParseError("INVALID_STOCK", "stock must be a non-negative integer")
    if parsed < 0:
        raise ParseError("INVALID_STOCK", "stock must be a non-negative integer")
    return parsed


def normalize_currency(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().upper()
    return normalized or None


def _aware_bangkok(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=BANGKOK)
    return value.astimezone(BANGKOK)


def parse_supplier_a_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return _aware_bangkok(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=BANGKOK)
    try:
        return _aware_bangkok(datetime.fromisoformat(str(value).strip()))
    except (ValueError, TypeError) as exc:
        raise ParseError("INVALID_TIMESTAMP", "supplier timestamp is invalid") from exc


def parse_supplier_b_timestamp(value: Any) -> datetime:
    try:
        parsed = datetime.strptime(str(value).strip(), "%d/%m/%Y %H:%M:%S")  # noqa: DTZ007 - source format has no offset
    except (ValueError, TypeError) as exc:
        raise ParseError(
            "INVALID_TIMESTAMP", "supplier timestamp must use DD/MM/YYYY HH:MM:SS"
        ) from exc
    return parsed.replace(tzinfo=BANGKOK)


def json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def observation_hash(values: Mapping[str, Any]) -> str:
    payload = json.dumps(
        json_safe(values), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(payload.encode("utf-8")).hexdigest()
