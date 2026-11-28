import pytest

from app.clock import TRIAL_NOW
from app.domain.catalogue_contract import normalize_requirements
from app.domain.matching import select_offer
from app.domain.matching import extra_constraint_checks
from app.domain.schemas import CatalogueOffer, RequirementSet, SupplierOffer


def evaluate(brand, constraints):
    requirements = normalize_requirements(RequirementSet(request_type="SPECIFICATION", category="Printer",
        quantity=2, extra_constraints=constraints), {})
    product = CatalogueOffer(id=1, sku_normalized="P100", brand=brand, category="Printer",
        cpu_family=None, installed_ram_gb=None, max_ram_gb=None, ssd_gb=None, os_edition=None,
        included_warranty_years=None, screen_size_inches=None, lifecycle="Active")
    offer = SupplierOffer(id=1, supplier_id=1, sku_normalized="P100", unit_cost_thb=100,
        stock_qty=2, currency_normalized="THB", source_timestamp=TRIAL_NOW,
        is_valid=True, validation_codes=[])
    return requirements, select_offer(requirements, [product], [offer], TRIAL_NOW)


def test_quotation_metadata_preserves_model_without_becoming_a_specification():
    request = RequirementSet(request_type='SPECIFICATION', category='Notebook', quantity=1,
        extra_constraints={'model': 'ThinkPad E14 G7', 'quotation_group': 'ใบที่ 3',
                           'customer_product_code': 'P00356'})
    normalized = normalize_requirements(request, {})
    assert normalized.extra_constraints == {'model': 'ThinkPad E14 G7'}
    assert normalized.preferences == {'quotation_group': 'ใบที่ 3', 'customer_product_code': 'P00356'}
    assert normalize_requirements(normalized, {}) == normalized


def test_razor_typo_is_normalized_for_computer_accessories():
    request = RequirementSet(request_type='SPECIFICATION', category='Accessory', brand='razor', quantity=1)
    assert normalize_requirements(request, {}).brand == 'Razer'


@pytest.mark.parametrize("brand,expected", [("HP", "OFFER_SELECTED"), ("Brother", "OFFER_SELECTED"),
    ("Canon", "NO_VALID_OFFER")])
def test_explicit_brand_alternatives_match_either_brand_without_widening(brand, expected):
    _, result = evaluate(brand, {"brand": "HP or Brother"})
    assert result.status == expected


def test_optional_brand_preference_is_preserved_without_excluding_other_brands():
    preference = "ต้องการ HP หากเป็นไปได้ แต่ยอมรับยี่ห้ออื่นได้ ไม่ใช่ข้อกำหนดบังคับ"
    requirements, result = evaluate("Brother", {"brand_preference": preference})
    assert result.status == "OFFER_SELECTED"
    assert requirements.extra_constraints == {}
    assert requirements.preferences == {"brand": preference}


@pytest.mark.parametrize("constraint", ["HP or Brother and Canon", "HP or (Brother and Canon)",
    "not HP or Brother", "HP or"])
def test_ambiguous_or_incomplete_alternatives_do_not_accept_hp(constraint):
    _, result = evaluate("HP", {"brand": constraint})
    assert result.status == "NO_VALID_OFFER"


def test_preferences_survive_persistence_round_trip_and_repeated_normalization():
    requirements, _ = evaluate("Brother", {"brand_preference": "HP preferred", "brand": "Brother"})
    restored = RequirementSet.model_validate_json(requirements.model_dump_json())
    restored = normalize_requirements(restored, {})
    assert restored.preferences == {"brand": "HP preferred"}
    assert restored.extra_constraints == {"brand": "Brother"}


def test_core_brand_conflict_is_not_resolved_by_an_alternative_match():
    from types import SimpleNamespace

    product = SimpleNamespace(brand="HP", attributes={}, attribute_units={},
        knowledge_evidence={"brand": {"status": "conflict"}})
    requirements = RequirementSet(request_type="SPECIFICATION", extra_constraints={"brand": "HP or Brother"})
    assert extra_constraint_checks(product, requirements)[0]["status"] == "conflict"


def test_core_decimal_attribute_can_satisfy_an_extra_numeric_constraint():
    from decimal import Decimal
    from types import SimpleNamespace

    product = SimpleNamespace(screen_size_inches=Decimal("15.6"), attributes={},
        attribute_units={}, knowledge_evidence={})
    requirements = RequirementSet(request_type="SPECIFICATION", extra_constraints={"screen_size_inches": ">= 15"})
    assert extra_constraint_checks(product, requirements)[0]["status"] == "pass"


def test_optional_preferences_preserve_existing_web_evidence_hash(monkeypatch):
    from app.domain.web_offer_evidence import digest
    from app.services.quotations import QuotationService
    from app.services.web_offers import requirements_hash

    request = RequirementSet(request_type="EXACT_SKU", exact_sku="P100", quantity=2)
    legacy = request.model_dump(mode="json", exclude={"preferences"})
    request.preferences = {"brand": "HP preferred"}
    monkeypatch.setattr(QuotationService, "_requirements", lambda *args: request)
    assert requirements_hash(None, None) == digest(legacy)


def test_keyboard_punctuation_and_known_aliases_preserve_region():
    from app.domain.catalogue_contract import attribute_matches

    requirements = normalize_requirements(RequirementSet(request_type="SPECIFICATION",
        extra_constraints={"keyboard_layout": "QWERTY – United States"}), {})
    assert requirements.extra_constraints["keyboard_layout"] == "QWERTY - United States"
    assert attribute_matches("keyboard_layout", "US QWERTY", "QWERTY – United States")
    assert not attribute_matches("keyboard_layout", "Thai QWERTY", "QWERTY – United States")
