from types import SimpleNamespace
import pytest

from app.services import knowledge_rollout


def test_deployment_default_does_not_activate_knowledge():
    from app.config import Settings
    assert Settings.model_fields["supplier_knowledge_mode"].default == "off"


@pytest.mark.parametrize("allowed,actual,mode,expected", [
    ("Printer", "Printer", "shadow", "shadow"),
    ("Printer", "Notebook", "active", "off"),
    ("Notebook", "Business notebook", "active", "active"),
    ("Notebook", "Laptop", "active", "active"),
    ("Notebook, Printer", "Printer", "active", "active"),
    ("Printer", None, "active", "off"),
    ("", "Printer", "off", "off"),
    ("", "Printer", "active", "active"),
])
def test_category_rollout(allowed, actual, mode, expected, monkeypatch):
    monkeypatch.setattr(knowledge_rollout, "get_settings", lambda: SimpleNamespace(
        supplier_knowledge_mode=mode, supplier_knowledge_categories=allowed))
    assert knowledge_rollout.mode_for(actual) == expected
