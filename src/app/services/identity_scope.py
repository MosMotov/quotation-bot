"""Explicit catalogue qualifiers that distinguish sellable configurations."""
from decimal import Decimal


CORE_CONFIGURATION = (
    "cpu_family", "installed_ram_gb", "ssd_gb", "os_edition", "included_warranty_years",
)
SCOPE_WORDS = {"region", "regional", "variant", "bundle", "bundled", "configuration", "condition"}
SCOPE_KEYS = {
    "demo_unit", "refurbished", "colour", "color", "colors", "color_code", "keyboard_layout",
    "cpu_model", "gpu_model", "gpu_vram_gb", "storage_capacity_gb", "hdd_gb", "screen_size_inches",
    "screen_resolution", "software_edition", "edition", "product_version", "keyboard_language", "warranty_type",
}


def normalized_scope_value(value):
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, dict):
        return {key: normalized_scope_value(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [normalized_scope_value(item) for item in value]
    return value


def catalogue_identity_scope(product):
    scope = {key: normalized_scope_value(getattr(product, key, None)) for key in CORE_CONFIGURATION
             if getattr(product, key, None) is not None}
    for key, value in (getattr(product, "attributes_json", None) or {}).items():
        if value is not None and (key in SCOPE_KEYS or SCOPE_WORDS.intersection(key.split("_"))):
            scope[key] = normalized_scope_value(value)
    return scope
