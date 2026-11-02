import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from app.domain.web_stock import has_confirmed_stock

EVIDENCE_TTL = timedelta(minutes=30)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def validate_evidence(row, quantity, now, current_requirements_hash, *, confirmed=True):
    if not row.is_current or row.requirements_hash != current_requirements_hash:
        raise ValueError("Offer or requirements changed; refresh and confirm again")
    if not row.checked_at or not timedelta(0) <= now - row.checked_at <= EVIDENCE_TTL:
        raise ValueError("Web evidence expired; refresh the retailer search")
    data = row.evidence_json
    if row.evidence_hash != digest({"evidence": data, "requirements": row.requirements_hash, "item_id": row.enquiry_item_id}):
        raise ValueError("Web evidence changed; refresh and confirm again")
    try:
        observed_cost = Decimal(str(data.get("unit_cost_thb")))
    except (InvalidOperation, TypeError):
        observed_cost = None
    if row.unit_cost_thb is None or observed_cost != row.unit_cost_thb or not row.product:
        raise ValueError("Offer has no verified numeric unit cost or product")
    if data.get("mismatched") or any(c.get("status") == "mismatch" for c in data.get("checks", [])):
        raise ValueError("Offer does not satisfy the requested specifications")
    if not has_confirmed_stock(data):
        raise ValueError("Offer is not available")
    count = data.get("stock_count")
    if not quantity or quantity <= 0 or (count is not None and count < quantity):
        raise ValueError("Insufficient stock for the requested quantity")
    if confirmed and (not row.confirmed_at or row.confirmed_quantity != quantity):
        raise ValueError("Confirm the web offer cost, quantity and unresolved evidence first")
