import pytest

from app.domain.catalogue_contract import needs_attribute_review
from app.domain.specifications import constraint_evidence


@pytest.mark.parametrize("requested,source,expected", [
    ("Bluetooth and (2.4GHz or wired)", "Wired only", "mismatch"),
    ("Bluetooth and (2.4GHz or wired)", "Bluetooth only", "mismatch"),
    ("Bluetooth and (2.4GHz or wired)", "Bluetooth + 2.4 GHz wireless", "matched"),
    ("Bluetooth and (2.4GHz or wired)", "Bluetooth and wired", "matched"),
    ("(Bluetooth or 2.4GHz) and USB receiver included", "Bluetooth only", "mismatch"),
    ("(Bluetooth or 2.4GHz) and USB receiver included", "Bluetooth, USB receiver sold separately", "mismatch"),
    ("(Bluetooth or 2.4GHz) and USB receiver included", "Bluetooth; USB receiver included", "matched"),
    ("(Bluetooth or 2.4GHz) and USB receiver included", "2.4GHz wireless; USB receiver included", "matched"),
    ("Bluetooth และ (2.4GHz หรือ wired)", "Wired only", "mismatch"),
    ("Bluetooth และ (2.4GHz หรือ wired)", "Bluetooth + 2.4GHz", "matched"),
    ("(Bluetooth/2.4GHz) and USB receiver included", "2.4GHz; USB receiver included", "matched"),
    ("(Bluetooth or 2.4GHz) and USB receiver included", "Wireless mouse", "unverified"),
])
def test_groups_require_all_capabilities_in_the_selected_alternative(requested, source, expected):
    assert constraint_evidence("connection", requested, source)[0] == expected


@pytest.mark.parametrize("requested", ["Bluetooth and (2.4GHz or wired", "Bluetooth or ()",
    "(Bluetooth))", "Bluetooth or", "and Bluetooth", "Bluetooth or or wired",
    "Bluetooth and 2.4GHz or wired", "Bluetooth or 2.4GHz and wired",
    "(" * 14 + "Bluetooth" + ")" * 14,
    " and ".join(["(Bluetooth or 2.4GHz)"] * 6)])
def test_ambiguous_malformed_or_excessive_groups_require_review(requested):
    assert needs_attribute_review({"connection": requested}, {"connection"})
    assert constraint_evidence("connection", requested, "Bluetooth + 2.4GHz + wired")[0] == "unverified"


@pytest.mark.parametrize("requested,source,expected", [
    ("NVMe and (PCIe 4.0 or PCIe 5.0)", "NVMe PCIe 4.0", "matched"),
    ("NVMe and (PCIe 4.0 or PCIe 5.0)", "PCIe 5.0", "unverified"),
    ("NVMe (PCIe 4.0 x4)", "NVMe PCIe 4.0 x4", "matched"),
    ("SATA III or NVMe", "SATA 6 Gb/s", "matched"),
])
def test_interface_groups_preserve_versions_and_implicit_qualifiers(requested, source, expected):
    assert constraint_evidence("interface", requested, source)[0] == expected


@pytest.mark.parametrize("source,expected", [("Bluetooth", "unknown"), ("Wired only", "fail"),
    ("Bluetooth; USB receiver included", "pass")])
def test_incomplete_compound_evidence_remains_researchable(source, expected):
    from types import SimpleNamespace
    from app.domain.matching import extra_constraint_checks
    from app.domain.schemas import RequirementSet

    product = SimpleNamespace(attributes={"connection": source}, attribute_units={}, knowledge_evidence={})
    requirements = RequirementSet(request_type="SPECIFICATION",
        extra_constraints={"connection": "(Bluetooth or 2.4GHz) and USB receiver included"})
    check = extra_constraint_checks(product, requirements)[0]
    assert check["status"] == expected
