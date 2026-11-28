"""Apply verified knowledge to transient offers without rewriting supplier data."""
from decimal import Decimal, InvalidOperation

from pydantic import ValidationError

from app.domain.attribute_queries import _convert
from app.domain.catalogue_contract import attribute_key
from app.domain.specifications import SPEC_KEYS, constraint_evidence
from app.domain.schemas import CatalogueOffer

CORE_UNITS = {"installed_ram_gb": "gb", "max_ram_gb": "gb", "ssd_gb": "gb",
              "screen_size_inches": "inch", "included_warranty_years": "years"}
CORE_TEXT = {"cpu_family", "os_edition"}


def apply_knowledge(offer, facts):
    values = offer.model_dump()
    for key, fact in facts.items():
        if key in {"brand", "model", "category", "sku_normalized", "manufacturer_part_number"}:
            continue
        core = key in CORE_UNITS or key in CORE_TEXT
        old = values.get(key) if core else values["attributes"].get(key)
        value = fact["value"]
        usable = fact["status"] == "verified"
        if usable and key in CORE_UNITS:
            try:
                if isinstance(value, bool):
                    raise ValueError("Boolean is not a measurement")
                value = _convert(Decimal(str(value)), fact["unit"], CORE_UNITS[key])
                usable = value is not None and value.is_finite()
                if key == "included_warranty_years" and usable:
                    usable = value == value.to_integral_value()
                    value = int(value) if usable else None
            except (ValueError, InvalidOperation, TypeError):
                usable = False
        if usable and core:
            try:
                value = getattr(CatalogueOffer.model_validate({**values, key: value}), key)
            except ValidationError:
                usable = False
        conflict = not usable or old is not None and old != value
        if key == "ports" and usable and isinstance(old, list) and all(isinstance(port, str) for port in old):
            conflict = bool(old) and constraint_evidence("interface", " AND ".join(old), str(value))[0] != "matched"
        if key in SPEC_KEYS:
            existing = [(name, observed) for name, observed in values["attributes"].items()
                        if attribute_key(name) == key and observed is not None]
            # More detailed verified capabilities may refine a partial description, but never contradict it.
            conflict = not usable or any(observed != value and
                constraint_evidence(key, observed, str(value))[0] != "matched" for _, observed in existing)
            conflict = conflict or any(values["attribute_units"].get(name) != fact["unit"] for name, _ in existing)
        if not core and old is not None and values["attribute_units"].get(key) != fact["unit"]:
            conflict = True
        evidence = {**fact, "status": "conflict" if conflict else "verified"}
        values["knowledge_evidence"][key] = evidence
        if core:
            values[key] = None if conflict else value
        else:
            values["attributes"][key] = None if conflict else value
            values["attribute_units"][key] = fact["unit"]
    return CatalogueOffer.model_validate(values)
