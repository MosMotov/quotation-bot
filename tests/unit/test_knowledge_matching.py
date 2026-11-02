from decimal import Decimal
import pytest

from app.services.knowledge_matching import apply_knowledge
from app.domain.matching import core_constraint_checks
from app.domain.schemas import RequirementSet
from tests.unit.test_matching import product


def fact(value, unit=None, status="verified"):
    return {"value": value, "unit": unit, "status": status, "assertion_ids": [1], "sources": []}


def test_verified_knowledge_fills_gaps_without_mutating_catalogue():
    original = product(installed_ram_gb=None)
    merged = apply_knowledge(original, {"installed_ram_gb": fact(16384, "MB"),
        "recommended_monthly_volume": fact(5000, "pages/month/device")})
    assert original.installed_ram_gb is None and original.attributes == {}
    assert merged.installed_ram_gb == Decimal(16)
    assert merged.attributes["recommended_monthly_volume"] == 5000
    assert merged.knowledge_evidence["installed_ram_gb"]["assertion_ids"] == [1]


def test_conflicting_or_invalid_knowledge_cannot_override_catalogue():
    merged = apply_knowledge(product(), {"installed_ram_gb": fact(16, "GB"),
        "ssd_gb": fact(-1, "GB"), "recommended_monthly_volume": fact(None, status="conflict")})
    assert merged.installed_ram_gb is None and merged.ssd_gb is None
    assert all(row["status"] == "conflict" for row in merged.knowledge_evidence.values())
    checks = core_constraint_checks(merged, RequirementSet(request_type="SPECIFICATION", quantity=1,
        category="Notebook", installed_ram_gb_min=16))
    assert next(c for c in checks if c["requirement"] == "installed_ram_gb_min")["status"] == "conflict"


def test_knowledge_cannot_change_product_identity():
    original = product()
    merged = apply_knowledge(original, {"brand": fact("Another"), "category": fact("Printer")})
    assert merged.brand == original.brand and merged.category == original.category


@pytest.mark.parametrize("key,source,status", [("connection", "Bluetooth", "verified"),
    ("connectivity", "Bluetooth", "verified"), ("connection", "Bluetooth only", "conflict"),
    ("connectivity", "Wired only", "conflict")])
def test_verified_capabilities_refine_partial_text_without_overriding_alias_conflicts(key, source, status):
    from app.domain.matching import extra_constraint_checks

    original = product(attributes={key: source})
    evidence = "Bluetooth; 2.4GHz wireless; USB receiver included"
    merged = apply_knowledge(original, {"connection": fact(evidence)})
    assert original.attributes == {key: source}
    assert merged.knowledge_evidence["connection"]["status"] == status
    requirements = RequirementSet(request_type="SPECIFICATION",
        extra_constraints={"connection": "(Bluetooth or 2.4GHz) and USB receiver included"})
    assert extra_constraint_checks(merged, requirements)[0]["status"] == ("pass" if status == "verified" else "conflict")
