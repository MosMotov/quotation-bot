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
                  "เครื่องพิมพ์": "printer", "ปริ้นเตอร์": "printer"}


def text_key(value):
    return " ".join(str(value).split()).casefold()


def category_key(value):
    key = text_key(value)
    if key in {text_key(v) for v in CATEGORY_ALIASES}:
        return "notebook"
    return CATEGORY_NAMES.get(key, key)


def category_retrieval_keys(requested):
    key = category_key(requested)
    keys = {key, *UNCLASSIFIED_CATEGORIES}
    if key == "notebook":
        keys.update(text_key(value) for value in NOTEBOOK_CATEGORIES)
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
    needs_type = actual in UNCLASSIFIED_CATEGORIES or (actual == "accessory" and category_key(requested) in ACCESSORY_TYPES)
    if not needs_type:
        return "fail"
    subtype, status = product_type_evidence(product)
    if status == "conflict":
        return status
    if not isinstance(subtype, str) or category_key(subtype) in UNCLASSIFIED_CATEGORIES | {"accessory"}:
        return "unknown"
    return "pass" if category_matches(subtype, requested) else "fail"


def category_matches(actual, requested):
    if category_key(requested) == "notebook":
        return text_key(actual) in {text_key(value) for value in NOTEBOOK_CATEGORIES}
    if category_key(requested) == "accessory" and category_key(actual) in ACCESSORY_TYPES:
        return True
    return category_key(actual) == category_key(requested)


def attribute_key(value):
    value = unicodedata.normalize("NFKC", text_key(value))
    key = re.sub(r"_+", "_", "".join(
        char if char.isalnum() or unicodedata.category(char).startswith("M") else "_"
        for char in value
    )).strip("_")
    return {"gpu": "gpu_model", "graphics_card": "gpu_model", "accessory_type": "product_type", **KEY_ALIASES}.get(key, key)


def attribute_value_key(key, value):
    if attribute_key(key) == "product_type":
        return category_key(value)
    if attribute_key(key) in SPEC_KEYS:
        value = re.sub(r"\bm\s*\.\s*2", "m2", spec_text(value))
        return re.sub(r"[\s-]+", "", value)
    value = text_key(value)
    if attribute_key(key) == "keyboard_layout":
        layout = re.sub(r"[\s‐‑–—−-]+", " ", value).strip()
        if layout in {"us qwerty", "qwerty us", "qwerty united states", "united states qwerty"}:
            return "us qwerty"
        if layout in {"thai qwerty", "qwerty thai", "th qwerty", "qwerty th"}:
            return "thai qwerty"
        return layout
    return re.sub(r"[\s-]+", "", value) if attribute_key(key) == "gpu_model" else value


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
            return any(attribute_value_key(key, actual) == attribute_value_key(key, option)
                       for option in alternatives if option.strip())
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
    for field, options in (
        ("category", "categories"), ("cpu_family", "cpu_families"),
        ("brand", "brands"), ("os_edition", "os_editions"),
    ):
        value = getattr(requirements, field)
        if value is None:
            continue
        key = category_key if field == "category" else text_key
        matches = [v for v in context.get(options, []) if key(v) == key(value)]
        if len(matches) == 1:
            updates[field] = matches[0]
    updates["extra_constraints"] = {}
    updates["preferences"] = dict(requirements.preferences)
    for key, value in requirements.extra_constraints.items():
        key = attribute_key(key)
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
        matches = [option for option in context.get("attribute_values", {}).get(key, [])
                   if attribute_value_key(key, option) == attribute_value_key(key, value)]
        if len(matches) == 1:
            updates["extra_constraints"][key] = matches[0]
    return requirements.model_copy(update=updates)
