import re
import unicodedata
from decimal import Decimal
from app.domain.attribute_queries import base_attribute_key, compare_attribute, supported_expression
from app.domain.specifications import KEY_ALIASES, NUMERIC_ATTRIBUTES, SPEC_KEYS, constraint_evidence, numeric_attribute_matches, spec_text, supports_spec_constraint


CATEGORY_ALIASES = ("Notebook", "Laptop", "โน้ตบุ๊ก", "โน๊ตบุ๊ค", "แล็ปท็อป")
NOTEBOOK_CATEGORIES = CATEGORY_ALIASES + (
    "Business notebook", "Gaming notebook", "Business laptop", "Gaming laptop",
)
ACCESSORY_TYPES = {"mouse", "keyboard", "headset", "webcam", "docking station", "adapter", "cable", "battery", "mouse pad"}
UNCLASSIFIED_CATEGORIES = {"unclassified", "unknown", ""}
CATEGORY_NAMES = {"เมาส์": "mouse", "mice": "mouse", "คีย์บอร์ด": "keyboard",
                  "เม้าส์": "mouse", "เมาส": "mouse", "เม้าส": "mouse",
                  "เครื่องพิมพ์": "printer", "ปริ้นเตอร์": "printer", "ปริ๊นเตอร์": "printer",
                  "เครื่องปริ้น": "printer", "เครื่องปริ้นท์": "printer", "เครื่องปริ๊นท์": "printer",
                  "พรินเตอร์": "printer", "printers": "printer",
                  "เครื่องพิมพ์เลเซอร์": "laser printer", "เครื่องพิมพ์อิงค์เจ็ท": "inkjet printer"}
PRINTER_TYPES = {"laser printer", "inkjet printer", "multifunction printer", "all-in-one printer",
                 "mono laser printer", "color laser printer"}


def text_key(value):
    return " ".join(str(value).split()).casefold()


_NOTEBOOK_ALIASES = frozenset(map(text_key, CATEGORY_ALIASES))
_NOTEBOOK_CATEGORIES = frozenset(map(text_key, NOTEBOOK_CATEGORIES))


def category_key(value):
    key = text_key(value)
    if key in _NOTEBOOK_ALIASES:
        return "notebook"
    return CATEGORY_NAMES.get(key, key)


def category_retrieval_keys(requested):
    key = category_key(requested)
    keys = {key, *UNCLASSIFIED_CATEGORIES}
    if key == "notebook":
        keys.update(_NOTEBOOK_CATEGORIES)
    if key == "printer":
        keys.update(PRINTER_TYPES)
    if key in PRINTER_TYPES:
        keys.add("printer")
    if key in ACCESSORY_TYPES:
        keys.add("accessory")
    if key == "accessory":
        keys.update(ACCESSORY_TYPES)
    keys.update(alias for alias, canonical in CATEGORY_NAMES.items() if canonical in keys)
    return keys


def category_constraint_status(product, requested):
    actual = category_key(product.category or "")
    if category_matches(product.category or "", requested):
        return "pass"
    needs_type = (actual in UNCLASSIFIED_CATEGORIES or (actual == "accessory" and category_key(requested) in ACCESSORY_TYPES)
                  or (actual == "printer" and category_key(requested) in PRINTER_TYPES))
    if not needs_type:
        return "fail"
    subtype, status = product_type_evidence(product)
    if status == "conflict":
        return status
    if not isinstance(subtype, str) or category_key(subtype) in UNCLASSIFIED_CATEGORIES | {"accessory", actual}:
        return "unknown"
    return "pass" if category_matches(subtype, requested) else "fail"


def category_matches(actual, requested):
    requested_key = category_key(requested)
    actual_key = category_key(actual)
    if requested_key == "printer" and actual_key in PRINTER_TYPES:
        return True
    if requested_key == "notebook":
        return text_key(actual) in _NOTEBOOK_CATEGORIES
    if requested_key == "accessory" and actual_key in ACCESSORY_TYPES:
        return True
    return actual_key == requested_key


def attribute_key(value):
    value = unicodedata.normalize("NFKC", text_key(value))
    key = re.sub(r"_+", "_", "".join(
        char if char.isalnum() or unicodedata.category(char).startswith("M") else "_"
        for char in value
    )).strip("_")
    return {"gpu": "gpu_model", "graphics_card": "gpu_model", "accessory_type": "product_type",
            "keyboard_language": "keyboard_layout", **KEY_ALIASES}.get(key, key)


def attribute_value_key(key, value):
    key = attribute_key(key)
    if key == "product_type":
        return category_key(value)
    if key in SPEC_KEYS:
        value = re.sub(r"\bm\s*\.\s*2", "m2", spec_text(value))
        return re.sub(r"[\s-]+", "", value)
    value = text_key(value)
    if key == "model":
        value = re.sub(r"(?<!\w)&(?!\w)", " and ", value)
        return re.sub(r"[\s‐‑–—−-]+", " ", value).strip()
    if key == "keyboard_layout":
        layout = re.sub(r"[\s‐‑–—−-]+", " ", value).strip()
        if layout in {"us qwerty", "qwerty us", "qwerty united states", "united states qwerty"}:
            return "us qwerty"
        if layout in {"thai qwerty", "qwerty thai", "th qwerty", "qwerty th"}:
            return "thai qwerty"
        return layout
    return re.sub(r"[\s-]+", "", value) if key == "gpu_model" else value


def product_type_evidence(product):
    if product.knowledge_evidence.get("product_type", {}).get("status") == "conflict":
        return None, "conflict"
    values = {category_key(value): value for key, value in product.attributes.items()
              if attribute_key(key) == "product_type" and isinstance(value, str) and value.strip()}
    if len(values) > 1:
        return None, "conflict"
    return (next(iter(values.values())), "known") if values else (None, "unknown")


def attribute_matches(key, actual, requested, *, unit=None):
    if actual is None:
        return False
    if attribute_key(key) in SPEC_KEYS:
        return constraint_evidence(key, requested, str(actual))[0] == "matched"
    if attribute_key(key) in NUMERIC_ATTRIBUTES:
        return numeric_attribute_matches(key, actual, requested, unit=unit)
    if isinstance(actual, (int, float, Decimal, bool, list, dict)) or unit is not None:
        return compare_attribute(attribute_key(key), actual, requested, unit=unit)
    if isinstance(requested, str):
        alternatives = re.split(r"\s+(?:or|หรือ)\s+", requested, flags=re.I)
        if len(alternatives) > 1:
            if any(not option.strip() for option in alternatives) or re.search(
                r"\b(?:and|not)\b|และ|ไม่ใช่|[()]", requested, flags=re.I
            ):
                return False
            return any(attribute_matches(key, actual, option, unit=unit)
                       for option in alternatives if option.strip())
    if attribute_key(key) == "model":
        actual_key, requested_key = attribute_value_key(key, actual), attribute_value_key(key, requested)
        if actual_key == requested_key:
            return True
        # A complete trailing model code may omit the family name, never its variant suffix.
        return (bool(re.fullmatch(r"(?=.*[a-z])(?=.*\d)[a-z0-9]+", requested_key))
                and actual_key.endswith(" " + requested_key))
    return attribute_value_key(key, actual) == attribute_value_key(key, requested)


def needs_attribute_review(constraints, supported):
    return any(
        (attribute_key(key) not in supported and base_attribute_key(attribute_key(key)) not in supported and NUMERIC_ATTRIBUTES.get(attribute_key(key)) not in supported)
        or not supports_spec_constraint(key, value)
        or not supported_expression(value)
        for key, value in constraints.items()
    )


def normalize_requirements(requirements, context):
    updates = {}
    if text_key(requirements.brand or '') == 'razor' and category_key(requirements.category or '') in {
            'accessory', 'mouse', 'keyboard', 'headset'}:
        updates['brand'] = 'Razer'
    for field, options in (
        ("category", "categories"), ("cpu_family", "cpu_families"),
        ("brand", "brands"), ("os_edition", "os_editions"),
    ):
        value = getattr(requirements, field)
        if value is None:
            continue
        key = category_key if field == "category" else text_key
        requested = key(value)
        matches = [v for v in context.get(options, []) if key(v) == requested]
        if len(matches) == 1:
            updates[field] = matches[0]
    updates["extra_constraints"] = {}
    updates["preferences"] = dict(requirements.preferences)
    for key, value in requirements.extra_constraints.items():
        key = attribute_key(key)
        if key == "quantity_unit" and text_key(value) in {"ชิ้น", "ตัว", "เครื่อง", "อัน", "unit", "units", "piece", "pieces"}:
            updates["preferences"][key] = value
            continue
        if category_key(requirements.category or "") == "ups":
            key = {"control_display": "display_technology", "rated_voltage_v": "voltage_v"}.get(key, key)
        if key in {'quotation_group', 'customer_product_code'}:
            updates['preferences'][key] = value
            continue
        if category_key(requirements.category or "") == "storage" and key == "ssd_interface":
            key = "interface"
        if key.endswith("_preference"):
            updates["preferences"][key.removesuffix("_preference")] = value
            continue
        if key == "gpu_model":
            value = re.sub(r"\s+GPU\s+included\s*$", "", str(value), flags=re.I)
        if key == "keyboard_layout":
            value = re.sub(r"[‐‑–—−]", "-", str(value))
        existing = updates["extra_constraints"].get(key)
        if existing is not None and attribute_value_key(key, existing) != attribute_value_key(key, value):
            raise ValueError(f"conflicting requirements for catalogue attribute: {key}")
        updates["extra_constraints"][key] = value
    for key, value in updates["extra_constraints"].items():
        options = context.get("attribute_values", {}).get(key, [])
        if not options:
            continue
        requested = attribute_value_key(key, value)
        matches = [option for option in options if attribute_value_key(key, option) == requested]
        if len(matches) == 1:
            updates["extra_constraints"][key] = matches[0]
    return requirements.model_copy(update=updates)
