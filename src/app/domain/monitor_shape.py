"""Identify screen shape in monitor requirements and source quotations."""
import re

from app.domain.catalogue_contract import category_key

SHAPE_KEYS = {"display_features", "screen_shape", "screen_type", "curvature", "screen_curvature", "curved"}
FLAT = re.compile(
    r"^\s*flat\s*$|\b(?:flat[- ](?:screen|panel|display|monitor)|non[- ]curved|not\s+curved)\b"
    r"|จอ(?:ภาพ)?แบน|จอ(?:ภาพ)?ไม่โค้ง", re.I,
)
CURVED = re.compile(
    r"\bcurved\b(?!\s+(?:stand|base|legs?|foot)\b)|\b[1-9][0-9]{2,4}\s*R\b"
    r"|จอ(?:ภาพ)?โค้ง|ความโค้ง|จอ.{0,18}?แบบโค้ง", re.I,
)


def screen_shape(text):
    flat = bool(FLAT.search(text))
    curved = bool(CURVED.search(FLAT.sub("", text)))
    return "flat" if flat and not curved else "curved" if curved and not flat else None


def simple_screen_shape(key, value):
    if key not in SHAPE_KEYS:
        return None
    if key == "curved" and isinstance(value, bool):
        return "curved" if value else "flat"
    if isinstance(value, str) and value.strip().casefold() in {
            "curved", "curved monitor", "curved screen", "จอโค้ง", "flat", "flat screen", "จอแบน"}:
        return screen_shape(value)
    return None


def monitor_shape_requirements(requirements):
    if requirements.category and category_key(requirements.category) != "monitor":
        return {}
    shapes = {}
    for key, value in requirements.extra_constraints.items():
        if key in SHAPE_KEYS and isinstance(value, str):
            shape = screen_shape(value)
            if shape:
                shapes[f"extra_constraints.{key}"] = shape
        elif key == "curved" and isinstance(value, bool):
            shapes["extra_constraints.curved"] = "curved" if value else "flat"
    return shapes
