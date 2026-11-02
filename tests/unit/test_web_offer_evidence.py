from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.domain import web_offer_evidence as web_offers


def snapshot(monkeypatch, **changes):
    now = datetime(2026, 10, 7, 12, tzinfo=timezone.utc)
    data = dict(unit_cost_thb="379", product="M185", url="https://www.bnn.in.th/th/p/m185_1",
        stock_status="in_stock", stock_text="In stock", stock_count=2, mismatched=[], checks=[])
    data.update(changes)
    row = SimpleNamespace(is_current=True, requirements_hash="req", checked_at=now,
        enquiry_item_id=1, evidence_json=data, evidence_hash=web_offers.digest({"evidence": data, "requirements": "req", "item_id": 1}),
        unit_cost_thb=Decimal("379"), product="M185", confirmed_at=now, confirmed_quantity=2)
    return row, SimpleNamespace(quantity=2), now


def test_confirmed_official_evidence_is_eligible(monkeypatch):
    row, item, now = snapshot(monkeypatch)
    web_offers.validate_evidence(row, item.quantity, now, "req")


@pytest.mark.parametrize("change", ["expired", "future", "modified", "unconfirmed", "stock", "mismatch", "requirements", "missing_price"])
def test_unsafe_snapshot_is_rejected(monkeypatch, change):
    row, item, now = snapshot(monkeypatch)
    if change == "expired":
        row.checked_at -= timedelta(minutes=31)
    elif change == "future":
        row.checked_at += timedelta(seconds=1)
    elif change == "modified":
        row.evidence_json["unit_cost_thb"] = "100"
    elif change == "unconfirmed":
        row.confirmed_at = None
    elif change == "stock":
        item.quantity = 3
    elif change == "mismatch":
        row, item, now = snapshot(monkeypatch, mismatched=["dpi"])
    elif change == "requirements":
        row.requirements_hash = "old"
    elif change == "missing_price":
        row.unit_cost_thb = None
    with pytest.raises(ValueError):
        web_offers.validate_evidence(row, item.quantity, now, "req")
