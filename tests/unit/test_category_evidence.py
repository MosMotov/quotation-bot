from types import SimpleNamespace

import pytest

from app.domain.catalogue_contract import category_constraint_status, category_retrieval_keys
from app.services.knowledge_rollout import mode_for, research_mode_for
from app.config import get_settings


@pytest.mark.parametrize("category,subtype,requested,status", [
    ("Accessory", None, "Mouse", "unknown"),
    ("Accessory", "Mouse", "เมาส์", "pass"),
    ("Accessory", "Mouse pad", "Mouse", "fail"),
    ("Accessory", "Keyboard and mouse combo", "Mouse", "fail"),
    ("Notebook", "Mouse", "Mouse", "fail"),
    ("Unclassified", None, "Printer", "unknown"),
    ("Unclassified", "Printer", "Printer", "pass"),
    ("Mouse", None, "Accessory", "pass"),
])
def test_broad_categories_need_product_type_evidence(category, subtype, requested, status):
    product = SimpleNamespace(category=category, attributes={"product_type": subtype}, knowledge_evidence={})
    assert category_constraint_status(product, requested) == status
    if category == "Accessory":
        product.knowledge_evidence = {"product_type": {"status": "conflict"}}
        assert category_constraint_status(product, requested) == "conflict"


def test_retrieval_keeps_broad_categories_and_thai_aliases():
    assert {"mouse", "เมาส์", "mice", "accessory", "unclassified"} <= category_retrieval_keys("Mouse")
    assert "notebook" not in category_retrieval_keys("Mouse")
    assert "เมาส์" in category_retrieval_keys("Accessory")


def test_category_rollout_allows_research_into_possible_parent_category(monkeypatch):
    monkeypatch.setenv("SUPPLIER_KNOWLEDGE_MODE", "active")
    monkeypatch.setenv("SUPPLIER_KNOWLEDGE_CATEGORIES", "Mouse")
    get_settings.cache_clear()
    try:
        assert mode_for("Accessory") == "off"
        assert research_mode_for("Accessory") == "active"
        assert research_mode_for("Unclassified") == "active"
        assert research_mode_for("Printer") == "off"
        monkeypatch.setenv("SUPPLIER_KNOWLEDGE_MODE", "off")
        get_settings.cache_clear()
        assert research_mode_for("Accessory") == "off"
    finally:
        get_settings.cache_clear()
